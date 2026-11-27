"""General-purpose planning and editable DOCX regressions for Batch 4."""

from copy import deepcopy
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
import pytest

from company_bid.extraction import _id, _index
from company_bid.models import DocumentPackage, SectionPlan, WritingTask, file_sha256
from company_bid.planning import _recognize_prescribed_cover, plan_bid
from company_bid.rendering import _render_bid, render_package
from company_bid.response_organization import organize_response
from company_bid.source_format_rendering import _form_fill_spans
from test_batch3_polish import _package
from test_planning import Context, add_unit, cite, extract, fixture, no_call, response


def _req(rid, title, category="procedure", mode="fixed_text"):
    return {"requirement_id": rid, "text": title, "category": category,
            "response_mode": mode, "source_refs": ["tender"]}


def _plan(identity, title, *, paragraphs=(), level=1, category="procedure", task=False,
          formatted=True, table_refs=(), attachment_refs=()):
    rid = "R-" + identity
    unit = WritingTask(unit_id="W-" + identity, title=title, objective="落实原文要求", must_cover=[title],
                       requirement_refs=[rid], forbidden_fields=["未核实事实"], completion_criteria=["覆盖原文"],
                       operation="bounded_new_draft", no_reference_reason="无冻结参考") if task else None
    plan = SectionPlan(section_id=_id("SEC-", identity) if formatted else identity, title=title,
                       kind="technical" if task else "facts", requirement_refs=[rid], source_refs=["tender"],
                       fixed_content=[{"kind": "paragraph", "text": text, "source_refs": ["tender"]} for text in paragraphs],
                       writing_tasks=[unit] if task else [], table_refs=table_refs,
                       attachment_refs=attachment_refs, level=level).model_dump()
    return plan, _req(rid, title, category, "writing" if task else "fixed_text"), (
        {"format_id": identity, "title": title, "citation": {"source_id": "tender"}} if formatted else None)


def _organize(*entries, attachments=None, proof_groups=(), retained=()):
    sections, requirements, formats = map(list, zip(*entries, strict=True))
    issues = []
    headings = {s["section_id"]: form for s, form in zip(sections, formats, strict=True) if s["section_id"] in retained}
    report = organize_response(sections, requirements, {r["requirement_id"]: r for r in requirements},
                               [form for s, form in zip(sections, formats, strict=True) if form and s["section_id"] not in headings],
                               {}, issues, attachments or [], {}, {"proof_groups": proof_groups},
                               preserve_grounded=True, preserved_format_headings=headings)
    return [s for s in sections if s["document_role"] == "response"], issues, report


@pytest.mark.parametrize(("echo", "real"), [
    ("一、投标函及投标函附录", "一、投标函及投标函附录"),
    ("三、投标保证金", "三、投标保证金（适用于电汇）"),
    ("八、其他材料", "八、其他资料"),
])
def test_toc_stub_only_moves_when_later_chapter_has_content(echo, real):
    stub = _plan("stub", echo, paragraphs=[echo, "【待补 M-001：内容】", "（待填写）"])
    unique = _plan("unique", "九、额外响应", paragraphs=["【待核】"])
    earlier_real = _plan("earlier-real", real, paragraphs=["保留独立证明和原表说明。"])
    later_real = _plan("later-real", real)
    child = _plan("child", "（一）证明原表", level=2, table_refs=["T"])
    formal, _, report = _organize(stub, unique, earlier_real, later_real, child,
                                   retained=[s[0]["section_id"] for s in (stub, later_real)])
    assert [s["title"] for s in formal if s["level"] == 1] == [unique[0]["title"], real, real, "补充响应与待核事项"]
    assert report["format_echo_section_ids"] == [stub[0]["section_id"]]
    assert stub[0]["fixed_content"][1]["text"] == "【待补 M-001：内容】"


def test_orphan_qualification_and_technical_units_follow_canonical_chapters():
    orphan = _plan("raw", "3.投标人资格要求", paragraphs=["3.1 保留资格原文"], level=2, category="qualification")
    supplement = _plan("sup", "补充响应内容", paragraphs=["原报名手续待核"], level=2)
    index = _plan("index", "初步评审索引表", level=2, table_refs=["INDEX"])
    first = _plan("first", "一、投标函", paragraphs=["原函正文"])
    technical = _plan("technical", "二、施工组织设计", paragraphs=["保留本章规定的编制说明。"])
    table = _plan("table", "附表一：设备配置", table_refs=["T"], level=2)
    qualification = _plan("qualification", "三、资格审查资料")
    basic = _plan("basic", "（一）投标人基本情况表", level=2, table_refs=["BASIC"])
    last = _plan("last", "四、其他资料", paragraphs=["规定提交其他证明。"])
    generated = [_plan(f"work-{i}", title, category="technical", task=True, formatted=False)
                 for i, title in enumerate(("技术评分响应", "施工计划", "进度网络图", "施工总平面图"))]
    commercial = _plan("other-work", "商务编写", category="commercial", task=True, formatted=False)
    formal, _, report = _organize(orphan, supplement, index, first, technical, table, qualification,
                                  basic, last, *generated, commercial)
    authored, = [s for s in formal if s["title"] == commercial[0]["title"]]
    assert authored["level"] == 1
    assert [s["title"] for s in formal] == [index[0]["title"], first[0]["title"], technical[0]["title"],
        table[0]["title"], *(s[0]["title"] for s in generated), qualification[0]["title"], basic[0]["title"],
        orphan[0]["title"], last[0]["title"], commercial[0]["title"], "补充响应与待核事项"]
    assert all(s[0]["level"] == 2 and s[0]["writing_tasks"] for s in generated)
    assert table[0]["table_refs"] == ["T"] and supplement[0]["document_role"] == "review"
    assert len(report["outline_moves"]) == 5


@pytest.mark.parametrize(("kind", "label", "cover_owner"), [
    ("financial_audit", "（二）近年财务状况表", False),
    ("financial_audit_report", "（二）财务报表", False),
    ("bank_opening_permit", "三、投标保证金（适用于银行电汇）", True),
    ("bank_account_license", "（一）投标人基本情况表", True),
])
def test_proof_bundle_moves_from_raw_or_mistaken_cover_owner(kind, label, cover_owner):
    origin = _plan("origin", "投标文件" if cover_owner else "3.2 财务要求", category="qualification", attachment_refs=["A1", "A2"],
                   formatted=cover_owner)
    if cover_owner:
        origin[2]["source_role"] = "prescribed_cover"
        origin[0]["fixed_content"] = [{"kind": "paragraph", "text": "投标人：____", "source_refs": ["tender"]}]
        origin[1]["category"] = "procedure"
    target = _plan("target", label, paragraphs=["所需证明依原件装配。"])
    attachments = [{"attachment_id": aid, "section_id": origin[0]["section_id"], "bundle_id": "B",
                    "requirement_refs": ["R-origin"], "source_refs": ["company"]} for aid in ("A1", "A2")]
    _, _, report = _organize(origin, target, attachments=attachments,
                             proof_groups=[{"proof_kind": kind, "attachment_ids": ["A1", "A2"]}],
                             retained=[target[0]["section_id"]])
    assert not origin[0]["attachment_refs"]
    assert target[0]["attachment_refs"] == ["A1", "A2"]
    assert all(a["section_id"] == target[0]["section_id"] for a in attachments)
    assert report["proof_relocations"][0]["requirement_refs"] == ["R-origin"]


def _form_lines(parsed, prefix, texts):
    return [add_unit(parsed, f"{prefix}{i}", text) for i, text in enumerate(texts)]


def _form(blocks, *, title=None, level=1):
    return {"title": title or blocks[0]["text"], "level": level, "citation": cite(blocks[0]),
            "content_block_ids": [b["block_id"] for b in blocks]}


def test_one_section_zero_cover_and_bidder_slots_from_frozen_profile(tmp_path):
    manifest, parsed = fixture(tmp_path)
    values = {"法定代表人": "合成代表", "报价": "99999", "授权代理人": "禁止使用的人名",
              "招标人": "禁止使用的招标人", "日期": "禁止使用的日期"}
    manifest["facts"].extend({"fact_id": f"F-{i}", "label": key, "value": value, "source_refs": ["company"]}
                             for i, (key, value) in enumerate(values.items()))
    cover = _form_lines(parsed, "C", ["（项目名称） 标段施工招标", "投标文件", "投标人：____（盖单位章）",
                                     "签字：____", "日期：____", "目录", "评审索引表"])
    bid = _form_lines(parsed, "B", ["一、投标函", "招标人：____", "地址：____", "投标人：____", "地 址：____",
                                   "法定代表人姓名：____", "报价：____", "标段：____", "日期：____"])
    tail = _form_lines(parsed, "BT", ["3．在本投标函中确认附表", "投标人全称：____"])
    identity = _form_lines(parsed, "I", ["二、法定代表人身份证明", "投标人名称：", "法定代表人：____",
                                        "姓名： 性别： 年龄： 职务："])
    power = _form_lines(parsed, "P", ["三、授权委托书", "单位名称：____", "授权代理人：____", "盖章：____"])
    history = _form_lines(parsed, "H", ["四、历史项目业绩", "投标人：____", "地址：____"])
    forms = [_form(cover, title="投标文件"), _form(bid), _form(tail, level=2), *map(_form, (identity, power, history))]
    forms[0]["citation"]["block_ids"] = [b["block_id"] for b in cover[:2]]
    extracted = extract(Context(), parsed, manifest, lambda payload: response(payload, formats=forms))
    original = deepcopy(extracted)
    plan = plan_bid(Context(), extracted, parsed, manifest, no_call, {"organize_response": True})
    block = next(s for s in plan["sections"] if s["section_id"] == plan["prescribed_cover_section_id"])
    assert [p["text"] for p in block["fixed_content"]] == [b["text"] for b in cover[1:5]]
    assert any(s["title"] == "目录" and s["document_role"] == "review" for s in plan["sections"])
    package = _package(plan)
    snapshot = package.model_dump()
    document = _render_bid(package)
    lines = [p.text for p in document.paragraphs]
    assert [p.text for p in document.paragraphs if p.style.name == "Title"] == [cover[0]["text"]]
    assert lines.count("投标文件") == 1 and lines.index("投标文件") < lines.index("目 录")
    assert [p.text for p in document.paragraphs if p.style.name == "Heading 1"][:4] == [b[0]["text"] for b in (bid, identity, power, history)]
    assert not document.sections[0]._sectPr.xpath("./w:pgNumType")
    assert f"投标人：{manifest['company']['name']} （盖单位章）" in lines
    assert f"投标人名称：{manifest['company']['name']}" in lines
    assert f"投标人全称：{manifest['company']['name']}" in lines
    assert f"单位名称：{manifest['company']['name']}" in lines
    assert f"地 址：{manifest['facts'][0]['value']}" in lines
    assert "法定代表人姓名：合成代表" in lines and "法定代表人：合成代表" in lines
    assert "姓名：合成代表 性别： 年龄： 职务：" in lines
    assert all(f"{label}：【待补】" in lines for label in ("招标人", "授权代理人", "报价", "标段", "日期", "签字", "盖章", "地址"))
    assert "投标人：____" in lines and "地址：____" in lines
    assert all(value not in "\n".join(lines) for key, value in values.items() if key != "法定代表人")
    assert extracted == original and package.model_dump() == snapshot


def test_cover_source_proof_excludes_ordinal_navigation_entries(tmp_path):
    manifest, parsed = fixture(tmp_path)
    source = _form_lines(parsed, "cover", ["（项目名称）施工招标", "投标文件", "投标人：____",
                                          "日期：____", "目 录", "一、投标函", "二、实施方案"])
    blocks, _, _ = _index(parsed, manifest)
    cover = _form(source, title="投标文件") | {"format_id": "F", "status": "prescribed", "requirement_refs": []}
    chapters = [cover]
    _recognize_prescribed_cover(chapters, blocks, {})
    assert len(chapters) == 2
    assert cover["source_role"] == "prescribed_cover"
    assert cover["content_block_ids"] == [b["block_id"] for b in source[:4]]
    assert chapters[1]["source_role"] == "response_navigation"
    assert chapters[1]["content_block_ids"] == [b["block_id"] for b in source[4:]]


def test_native_fill_keeps_the_editable_rule_and_neighbouring_text():
    text, spans = _form_fill_spans("投标人：____（盖单位章）", [(4, 8, 95), (8, 14, 72)], (4, 8, "合成单位"))
    assert text == "投标人：合成单位（盖单位章）"
    assert [text[left:right] for left, right, _ in spans] == ["合成单位", "（盖单位章）"]
    text, spans = _form_fill_spans("地址：", [(3, 3, 120)], (3, 3, "测试路"))
    assert spans == [(3, 6, 120)] and text == "地址：测试路"


def test_review_index_resolves_substantive_targets_and_clears_only_satisfied_issues(tmp_path):
    manifest, _ = fixture(tmp_path)
    for source in manifest["sources"]:
        path = Path(source["path"])
        path.write_text(source["title"], encoding="utf-8")
        source["sha256"] = file_sha256(path)
    refs = {"requirement_refs": ["R"]}
    req = _req("R", "按评审表填写文件所在页码。")
    issues = [{"issue_id": f"M-{i:03}", "section_id": "INDEX", **refs, "title": f"第{i}项页码待填写",
               "reason": "需核对页码", "action": "待补原件位置", "source_requirement": req["text"]} for i in range(1, 7)]

    def cell(text="", *ids):
        return {"text": text, "issue_refs": [f"M-{i:03}" for i in ids]}

    rows = [[cell("评审因素"), cell("所在页码")], [cell("投标保证金"), cell("____", 1)],
            [cell("投标文件格式"), cell("", 2)], [cell("未知事项"), cell("", 3)],
            [cell("投标保证金"), cell("12")], [cell("投标保证金"), cell("", 4)], [cell("未知资料"), cell("", 4)],
            [cell("项目经理业绩"), cell("", 5)], [cell("拟派项目经理资质"), cell("", 6)]]
    index = {"section_id": "INDEX", "title": "初步评审索引表", **refs, "blocks": [{"kind": "table", **refs, "table": {
        "table_id": "T", "section_id": "INDEX", "title": "初步评审索引表", **refs, "columns": ["评审因素", "所在页码"],
        "source_refs": ["tender"], "header_from_columns": False, "repeat_header_rows": 1, "rows": rows}},
        *({"kind": "issue", "issue_id": issue["issue_id"], **refs} for issue in issues)]}

    def section(sid, title, text, **kwargs):
        return {"section_id": sid, "title": title, **refs, "blocks": [{"kind": "paragraph", "text": text}], **kwargs}

    sections = [index, section("COVER", "01. 投标文件", "封面示例"), section("STUB", "三、投标保证金", "【待补】"),
                section("REAL", "三、投标保证金（适用于银行电汇）", "所附资料按要求核对。"),
                section("OTHER", "三、投标保证金（适用于电子保函）", "保函按照原件办理。"),
                section("LETTER", "3．随同本投标函提交投标保证金一份", "保留投标函原文。", level=2),
                section("EXPERIENCE", "四、近年完成的类似项目业绩", "企业业绩资料。"),
                section("QUALIFICATION", "五、投标人基本情况表", "企业资质资料。"),
                section("MANAGER", "六、项目经理简历", "人员情况记录。"),
                section("REVIEW", "未知事项", "原文另行复核。", document_role="review")]
    package = DocumentPackage.model_validate({key: manifest[key] for key in ("project", "company", "sources")}
        | {"synthetic": True, "title": "合成标书", "preparation_note": "索引测试", "requirements": [req],
           "issues": issues, "sections": sections})
    snapshot = package.model_dump()
    rendered = render_package(package, tmp_path / "output", review_document_mode="layered")
    assert rendered["issue_ids"] == ["M-002", "M-003", "M-004", "M-005", "M-006"]
    assert set(rendered["review_document_index"]["body_issue_ids"]) == set(rendered["issue_ids"])
    shared = next(row for row in rendered["review_document_index"]["issues"] if row["issue_id"] == "M-004")
    assert [slot["row"] for slot in shared["slots"]] == [7]
    doc = Document(rendered["bid_docx"]["path"])
    actual = next(p for p in doc.paragraphs if p.text == sections[3]["title"])
    target = actual._p.xpath("./w:bookmarkStart")[0].get(qn("w:name"))
    table, = doc.tables
    for row in (1, 5):
        result = table.cell(row, 1)
        instruction, = result._tc.xpath(".//w:instrText")
        assert instruction.text.strip() == f"PAGEREF {target} \\h"
        assert not result._tc.xpath(".//w:color[@w:val='A80000']")
        assert "待补" not in result.text
    for row, issue in ((2, "M-002"), (3, "M-003"), (6, "M-004"), (7, "M-005"), (8, "M-006")):
        assert f"【待补 {issue}】" in table.cell(row, 1).text
        assert not table.cell(row, 1)._tc.xpath(".//w:instrText")
    assert table.cell(4, 1).text == "12" and package.model_dump() == snapshot
