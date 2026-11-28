from hashlib import sha256

from company_bid.commitment_planning import PENDING_LABEL, commitment_review_only_sections, plan_commitment_tasks
from company_bid.models import PreparedBid

from test_planning import fixture


def requirement(rid, text, source="tender", *, category="technical", mode="fixed_text", **values):
    return {"requirement_id": rid, "text": text, "source_refs": [source], "category": category, "response_mode": mode, **values}


def paragraph(text, source="tender"):
    return {"kind": "paragraph", "text": text, "source_refs": [source]}


def section(sid, title, refs, blocks=()):
    return {"section_id": sid, "title": title, "requirement_refs": refs, "kind": "facts", "fixed_content": list(blocks)}


def prepared(tmp_path, requirements, sections, sources=()):
    manifest, _ = fixture(tmp_path)
    return PreparedBid.model_validate(
        {key: manifest[key] for key in ("company", "project", "sources", "preparation_note")}
        | {"requirements": requirements, "sections": sections, "sources": [*manifest["sources"], *sources]})


def test_quality_and_after_service_keep_independent_scopes(tmp_path):
    quote = "验收不合格的，应按采购人确认的范围完成复验；仅在复验合格后提交签认。"
    model = prepared(tmp_path, [
        requirement("Q", "1 质量保证承诺书\n（格式自拟，签字并加盖公章）"),
        requirement("A", "2 售后服务承诺\n（格式自拟，签字并加盖公章）"),
        requirement("SC", "质量方案达到评分标准得（7,10］分。", evaluation_category="technical"),
        requirement("P", "在采购系统提交报价后方可参与开评标。", category="procedure"),
        requirement("W", quote),
        requirement("C", "技术服务内容：提供现场施工、出具质量报告、办理合同其他服务。"),
        requirement("X", "在其他工程中执行质量维修并免费服务30年。"),
    ], [
        section("Q", "1 质量保证承诺书", ["Q", "SC", "P", "W", "C"]),
        section("A", "2 售后服务承诺", ["A"]),
        section("X", "其他工程", ["X"]),
    ])
    drafts = plan_commitment_tasks(model, source_drafts=True)
    quality = "\n".join(drafts["Q"]["paragraphs"])
    service = "\n".join(drafts["A"]["paragraphs"])
    assert quote in quality and "复验" in quality and PENDING_LABEL in quality
    assert "成果相关的咨询" in service and "联络方式" in service and PENDING_LABEL in service
    for text in (quality, service):
        assert all(forbidden not in text for forbidden in ("评分标准", "采购系统", "技术服务内容", "免费服务30年"))
    assert drafts["Q"]["requirement_refs"] == ["W"]
    assert drafts["A"]["requirement_refs"] == ["A"]


def test_blank_form_frame_survives_while_fixed_promises_are_protected(tmp_path):
    frame = [paragraph(text) for text in (
        "（项目名称）", "致：合成采购单位", "我方承诺如下：", "投标人：____（盖章）",
        "法定代表人或其委托代理人：______（签字）", "签署日期：___年___月___日")]
    reqs = [
        requirement("F", "质量保证承诺书（自拟格式）"),
        requirement("L", "售后服务承诺（格式自拟）"),
    ]
    complete = paragraph("在保修期内，如出现因投标人原因导致的缺陷，投标人按合同负责；其他情况由双方书面确认。")
    model = prepared(tmp_path, reqs, [
        section("F", "质量保证承诺书", ["F"], frame),
        section("L", "售后服务承诺", ["L"], [*frame[:3], complete, *frame[3:]]),
    ])
    drafts = plan_commitment_tasks(model, source_drafts=True)
    assert set(drafts) == {"F"}
    paragraphs = drafts["F"]["paragraphs"]
    assert paragraphs[0] == PENDING_LABEL
    assert paragraphs[1:4] == [p["text"] for p in frame[:3]]
    assert paragraphs[-3:] == [p["text"] for p in frame[-3:]]
    assert paragraphs.count("致：合成采购单位") == 1


def test_source_bound_unsigned_frame_does_not_require_an_explicit_format_instruction(tmp_path):
    title = "售后服务承诺"
    manifest, _ = fixture(tmp_path)
    tender = manifest["sources"][0]
    head = tender | {"source_id": "HEAD", "provenance": "original", "synthetic": False,
        "locator": f"paragraph:title; basis=native_block_text_v1; chars[0:{len(title)}]; quote_sha256={sha256(title.encode()).hexdigest()}"}
    form = [paragraph("项目名称：____________"), paragraph("响应人：（盖单位章）"), paragraph("年 月 日")]
    model = prepared(tmp_path, [requirement("R", title, "HEAD")], [section("A", title, ["R"], form)], [head])
    result = plan_commitment_tasks(model, source_drafts=True)["A"]
    assert "成果相关的咨询" in "\n".join(result["paragraphs"])
    assert all(block["text"] in result["paragraphs"] for block in form)


def test_project_display_name_does_not_become_an_unsourced_commitment_name(tmp_path):
    title = "质量保证承诺书"
    model = prepared(tmp_path, [requirement("R", f"{title}（格式自拟）")], [section("S", title, ["R"])])
    frozen = model.model_dump(mode="json")
    frozen["project"]["name"] = "平台内部批次别名"
    text = "\n".join(plan_commitment_tasks(frozen, source_drafts=True)["S"]["paragraphs"])
    assert "关于本项目" in text and "平台内部批次别名" not in text


def test_only_proved_complete_rules_enter_mixed_chapter_draft(tmp_path):
    heading = "八、补充资料"
    related = "（1）就各单位有无共同负责人、控制关系分别出具情况说明。（自定格式）"
    disclosure = "（2）就可能影响采购公正性的利益冲突提供书面声明。（格式自拟）"
    manager = "（3）拟任项目负责人在开工至验收期间不可兼任其他在建工程职务，变更人员须取得采购人书面认可。（提供承诺书，格式自制）"
    prior = "（4）就是否承担设计咨询以及参与项目前期准备、工程监理服务和所涉附属单位关系提交声明。（格式自行拟定）"
    other = "（5）就随设备交付包装的回收、接收单位及验收例外提交说明。（格式自行编制）"
    loose = "（6）投标人不涉及前期准备。（格式自制）"
    manifest, _ = fixture(tmp_path)
    tender = manifest["sources"][0]
    refs = []
    for key, text, basis in (("HEAD", heading, "native_block_text_v1"), ("U", related, "native_block_text_v1"),
                             ("Q", disclosure, "native_block_text_v1"), ("M", manager, "native_block_text_v1"),
                             ("P", prior, "native_block_text_v1"), ("O", other, "native_block_text_v1")):
        refs.append(tender | {"source_id": key, "provenance": "original", "synthetic": False,
                    "locator": f"paragraph:{key}; basis={basis}; chars[0:{len(text)}]; quote_sha256={sha256(text.encode()).hexdigest()}"})
    model = prepared(tmp_path, [
        requirement("R-FORM-A", heading, "HEAD", category="procedure"),
        requirement("U", related, "U", category="qualification", mode="attachment"),
        requirement("Q", disclosure, "Q", category="qualification", mode="attachment"),
        requirement("M", manager, "M", category="qualification", mode="attachment"),
        requirement("P", prior, "P", category="qualification", mode="attachment"),
        requirement("O", other, "O", category="technical"),
        requirement("L", loose, category="qualification", mode="attachment"),
    ], [section("MIX", heading, ["R-FORM-A", "U", "Q", "M", "P", "O", "L"], [paragraph(disclosure, "Q")])], refs)
    draft = plan_commitment_tasks(model, source_drafts=True)["MIX"]
    text = "\n".join(draft["paragraphs"])
    assert draft["requirement_refs"] == ["U", "Q", "M", "P", "O"]
    assert draft["paragraphs"][0] == disclosure and manager in text and loose not in text
    assert "利害关系核查结果（据实填写）：____________" in text and "采购人书面认可" in text
    assert "涉及单位名称、关系类型及核查依据：____________" in text
    assert "拟派项目负责人：____________" in text and "相关法人或附属机构关系" in text
    assert other in text and "本条适用情况及拟承诺或拟声明内容：____________" in text
    assert "我司与招标人不存在" not in text


def test_only_whole_applicable_contract_terms_are_kept_readonly(tmp_path):
    warranty = ("质量保证期自成果验收合格后12个月。甲方在质量保证期发现成果不符合合同约定的质量标准，"
                "乙方负责免费修改并承担鉴定费用。质量保证金仅在合同约定适用时按约定处理。")
    correction = ("第八条 验收和质量保证期\n验收程序：甲方收到成果后按约定验收；验收不合格时乙方需按甲方意见免费修改或重新制作，"
                  "自不合格之日起 日内重新提请验收。")
    cross_project = "乙方应就其他项目的技术咨询及时书面答复。"
    manifest, _ = fixture(tmp_path)
    root = manifest["sources"][0]
    sources = [root | {"source_id": key, "provenance": "original", "synthetic": False, "sha256": file_sha,
                "locator": f"paragraph:{key}; basis=consecutive_blocks_lf_v1; chars[0:{len(text)}]; quote_sha256={sha256(text.encode()).hexdigest()}"}
               for key, text, file_sha in (("W", warranty, "a" * 64), ("C", correction, "a" * 64), ("X", cross_project, "c" * 64))]
    model = prepared(tmp_path, [
        requirement("Q", "质量保证承诺书（格式自拟）"),
        requirement("A", "售后服务承诺（格式自拟）"),
        requirement("W", warranty, "W", category="commercial"),
        requirement("C", correction, "C", category="commercial"),
        requirement("X", cross_project, "X", category="commercial"),
    ], [
        section("Q", "质量保证承诺书", ["Q"]),
        section("A", "售后服务承诺", ["A"]),
        section("C", "合同材料", ["W", "C", "X"]),
    ], sources)
    drafts = plan_commitment_tasks(model, source_drafts=True)
    quality = "\n".join(drafts["Q"]["paragraphs"])
    after_service = "\n".join(drafts["A"]["paragraphs"])
    assert correction in quality and warranty in quality
    assert warranty not in after_service and correction not in after_service and cross_project not in after_service
    assert "《质量保证承诺书》" in after_service and "起算、适用条件、费用和违约责任" in after_service
    assert after_service.count("《质量保证承诺书》") == 1
    assert drafts["Q"]["readonly_requirement_refs"] == ["W", "C"]
    assert drafts["A"]["readonly_requirement_refs"] == ["W"]
    assert drafts["A"]["cross_reference_requirement_refs"] == ["W"]
    assert drafts["A"]["requirement_refs"] == ["A"]


def test_mixed_qualification_table_is_diagnostic_only_and_preserves_its_quote(tmp_path):
    tsv = "1\t业绩要求\t相似工程\n2\t人员要求\t相应证书及承诺。"
    manifest, _ = fixture(tmp_path)
    source = manifest["sources"][0] | {"source_id": "GRID", "provenance": "original", "synthetic": False,
                                       "locator": "table[0]; basis=table_rows_tsv_v1; chars[0:21]"}
    model = prepared(tmp_path, [requirement("GRID", tsv, "GRID", category="qualification", mode="attachment")], [
        section("R", "（5）自拟承诺待补", ["GRID"], [paragraph("响应要求（招标原文）：\n" + tsv, "GRID")]),
        section("K", "承诺函（自拟格式）", ["GRID"], [paragraph(tsv, "GRID"), paragraph("盖章：____")]),
    ], [source])
    assert commitment_review_only_sections(model) == {"R": ["GRID"]}
    assert model.sections[0].fixed_content[0].text.endswith(tsv)
