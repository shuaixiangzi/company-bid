"""Regression tests for Phase 1 (guardrail DOCX form matching, template edit boundaries,
pre-publish LLM clean-room pass) and Phase 2 (company letter templates library & MCP tool)."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from docx import Document
import pytest

HARNESS_DIR = Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

import clean_room  # noqa: E402
import draft  # noqa: E402
import guardrail  # noqa: E402
import knowledge  # noqa: E402

from company_bid.platform.letter_template_extractor import extract_docx_letter_text  # noqa: E402
from company_bid.platform.letter_templates import (  # noqa: E402
    DEFAULT_LETTER_TEMPLATES,
    LETTER_PRECEDENCE_RULE_ZH,
    LetterTemplateCreate,
    LetterTemplatePatch,
    LetterTemplateSampleRequest,
    render_letter_template_sample_docx,
)


# ---------------------------------------------------------------------------
# 1. Template edit boundaries (draft._validate_template_edit)
# ---------------------------------------------------------------------------


def test_template_edit_allows_placeholder_example_list_and_blocks_real_figures():
    before = (
        "类似项目：\n"
        "1、***项目，合同额***万元；\n"
        "2、***项目，合同额***万元；\n"
        "3、***项目，合同额***万元；\n"
        "4、***项目，合同额***万元；\n"
        "……"
    )
    after = (
        "类似项目：\n"
        "1、海南管网2023年阴极保护及防腐修复项目，合同额38.9893万元；\n"
        "2、云南输油二部外检测阴极保护整改项目，合同额48.9202万元；\n"
        "3、日仪线阳极地床整治工程，合同额16.895万元；\n"
        "4、榆林压气站区域阴极保护地床整改项目，合同额52.8995万元；\n"
        "5、江西省天然气投资有限公司全线阴保有效性评价项目，合同额62.2896万元；"
    )
    assert draft._validate_template_edit(before, after) is True

    # Modifying fixed leading label must still fail
    with pytest.raises(ValueError):
        draft._validate_template_edit(before, after.replace("类似项目：", "其他业绩："))

    # Modifying established multi-digit numbers in a non-placeholder numbered list must fail
    real_list = "1、最高限价724216.91元；\n2、安全生产费10674.89元"
    with pytest.raises(ValueError):
        draft._validate_template_edit(real_list, "1、最高限价999999元；\n2、安全生产费0元")


def test_template_edit_allows_wide_blanks_currency_slash_choices_and_x_unit():
    # Wide blank run + paren hint removal
    b1 = "本人，        （法人姓名），在此代表响应人                 声明以下事宜："
    assert draft._validate_template_edit(
        b1, "本人，王红军，在此代表响应人青岛雅合科技发展有限公司声明以下事宜："
    ) is True
    assert draft._validate_template_edit(
        b1, "本人，王红军（法人姓名），在此代表响应人青岛雅合科技发展有限公司声明以下事宜："
    ) is True

    # Currency prefix blank slot (￥        )
    b2 = "3．投标保证金：          万元（大写）（￥        ），投标保证金形式：         。"
    assert draft._validate_template_edit(
        b2, "3．投标保证金：/万元（大写）（￥/），投标保证金形式：/。"
    ) is True
    with pytest.raises(ValueError):
        draft._validate_template_edit(b2, "3．投标保证金：本项目不适用。")

    # Slash-choice toggle and x-before-unit placeholder
    assert draft._validate_template_edit(
        "响应人当前是/否正涉及重大诉讼及仲裁",
        "响应人当前否正涉及重大诉讼及仲裁",
    ) is True
    assert draft._validate_template_edit(
        "响应人近x 年有/无重大诉讼及仲裁",
        "响应人近3年无重大诉讼及仲裁",
    ) is True
    with pytest.raises(ValueError):
        draft._validate_template_edit(
            "响应人当前是/否正涉及重大诉讼及仲裁",
            "响应人当前随便正涉及重大诉讼及仲裁",
        )


# ---------------------------------------------------------------------------
# 2. Guardrail DOCX source_table matching & PDF outer page-border frame filter
# ---------------------------------------------------------------------------


def test_guardrail_recognizes_docx_source_table_and_skips_pdf_page_border_frames():
    docx_sid = "tender-docx-1"
    pdf_sid = "tender-pdf-1"

    docx_table_summary = {
        "type": "table",
        "rows": [
            ["类似项目：\n1、***项目，合同额***万元；"],
            ["近年受上级奖励和处罚情况："],
        ],
        "merges": [],
    }
    docx_table_detail = {
        "type": "table",
        "rows": [
            ["项目名称", ""],
            ["项目业主名称", ""],
            ["合同价格", ""],
            ["备注", ""],
        ],
        "merges": [],
    }

    fake_pages = [
        (pdf_sid, 125, "第六章 响应文件格式\n十、近年完成的类似项目情况表\n1.近年完成的类似项目情况汇总"),
        (pdf_sid, 126, "2、近年完成的类似项目情况表\n项目名称"),
        (pdf_sid, 131, "十四、施工组织设计\n1．响应人应参考以下要点编制"),
    ]
    fake_grids = {
        125: [
            # Outer PDF page-border box wrapping heading + page number 125
            {"rows": [["十、近年完成的类似项目情况表\n1.近年完成的类似项目情况汇总", ""], ["详见采购公告业绩要求\n125", ""]], "merges": []},
            # Real table with an extra blank trailing row in PDF grid extraction
            {"rows": [["类似项目：\n1、***项目，合同额***万元；"], ["近年受上级奖励和处罚情况："], [""]], "merges": []},
        ],
        126: [
            # Outer PDF page-border box wrapping inner table labels
            {"rows": [["2、近年完成的类似项目情况表\n项目名称\n项目业主名称\n合同价格", ""], ["备注\n126", ""]], "merges": []},
            # Real table
            {"rows": [["项目名称", ""], ["项目业主名称", ""], ["合同价格", ""], ["备注", ""], ["", ""]], "merges": []},
        ],
        131: [
            # Pure instruction outer frame with page number 131
            {"rows": [["十四、施工组织设计\n1．响应人应参考以下要点编制本工程的施工组织设计"], ["131"]], "merges": []},
        ],
    }

    loaded = SimpleNamespace(
        pdf_row={"source_id": pdf_sid},
        docx_blocks={docx_sid: [docx_table_summary, docx_table_detail]},
        tender_pages=lambda: fake_pages,
        _page_grids=lambda page, sid: fake_grids.get(page, []),
    )

    # Case A: Chapter keeps official DOCX source_tables AND adds a supplemental 6x5 summary table -> 0 findings!
    docs_ok = {
        "bid": [
            ("ch10_perf", [
                {"type": "heading", "level": 1, "text": "十、近年完成的类似项目情况表"},
                {"type": "source_table", "source_id": docx_sid, "block": 1},
                {"type": "table", "rows": [["序号", "项目名称", "合同额", "年份", "业主"], ["1", "A", "50", "2024", "甲"]]},
                {"type": "heading", "level": 2, "text": "2、近年完成的类似项目情况表"},
                {"type": "source_table", "source_id": docx_sid, "block": 2},
                {"type": "table", "rows": [["序号", "补充列"], ["1", "明细"]]},
            ]),
            ("ch14_scheme", [
                {"type": "heading", "level": 1, "text": "十四、施工组织设计"},
                {"type": "table", "rows": [["章", "要点"], ["1", "HSE"]]},
            ]),
        ]
    }
    findings_ok: list[dict] = []
    guardrail._check_native_response_forms(loaded, docs_ok, findings_ok)
    assert findings_ok == []

    # Case B: Chapter DROPS official DOCX source_table and replaces it with hand-made 2x2 table -> MUST still flag!
    docs_bad = {
        "bid": [
            ("ch10_perf", [
                {"type": "heading", "level": 1, "text": "十、近年完成的类似项目情况表"},
                {"type": "table", "rows": [["序号", "项目名称"], ["1", "A"]]},
            ]),
        ]
    }
    findings_bad: list[dict] = []
    guardrail._check_native_response_forms(loaded, docs_bad, findings_bad)
    # Both real tables (p125 table 2 & p126 table 2) must be flagged; outer page-border frames stay ignored!
    assert {f["location"] for f in findings_bad} == {"tender:page:125:table:2", "tender:page:126:table:2"}
    assert all(f["rule"] == "native_response_form_replaced" for f in findings_bad)


# ---------------------------------------------------------------------------
# 3. Pre-publish Clean-Room semantic prose pass (clean_room.py)
# ---------------------------------------------------------------------------


def test_clean_room_extract_apply_safety_invariants_and_cache(tmp_path: Path, monkeypatch):
    docs = {
        "bid": [
            ("cover", [{"type": "p", "text": "项目编号：GXCZ-001"}]),
            ("ch5_bond", [
                {"type": "heading", "level": 1, "text": "五、保证金"},
                {"type": "p", "text": "履约保证金前附表第12项原文为空白（见【待办-P3-#3】），成交后办理。"},
            ]),
            ("ch8_cert", [
                {"type": "heading", "level": 1, "text": "八、营业执照、资质证书等"},
                {"type": "p", "text": "本部分附具企业营业执照原件扫描件（均取自公司档案原件）。"},
                {"type": "p", "text": "证书编号：D237011892；有效期至：2029-07-19。对应采购公告2.2（1）资质要求。"},
                {"type": "group", "group_id": "g1"},
            ]),
            ("ch10_perf", [
                {"type": "heading", "level": 1, "text": "十、业绩"},
                {"type": "p", "text": "公司档案标注为“项目经理业绩”的原件扫描件如下（请经办按招标资格要求口径核对）："},
                {"type": "p", "text": "发包人：国家管网；合同额116.2057万元；合同签订年份：2025年。"},
                {"type": "group", "group_id": "g2"},
            ]),
            ("ch11_credit", [
                {"type": "heading", "level": 1, "text": "十一、企业信誉情况"},
                {"type": "p", "text": "采购公告2.4信誉要求：（注：评审小组登录网站查询）。"},
                {"type": "p", "text": "致：国家管网湖南分公司"},
                {"type": "p", "text": "我方承诺近三年无重大违法违规记录。"},
                {"type": "p", "text": "响应人（盖章）：青岛雅合科技发展有限公司"},
            ]),
        ],
        "issues": [("intro", [{"type": "p", "text": "待办清单"}])],
    }

    candidates = clean_room.extract_candidates(docs)
    cand_ids = {c["id"] for c in candidates}
    # Cover & protected formal lines (致： / 我方承诺 / 响应人（盖章）) must be excluded
    assert not any(cid.startswith("cover:") for cid in cand_ids)
    assert "ch11_credit:2" not in cand_ids
    assert "ch11_credit:3" not in cand_ids
    assert "ch11_credit:4" not in cand_ids
    # Target leaky paragraphs MUST be candidates with next_type context
    by_id = {c["id"]: c for c in candidates}
    assert by_id["ch10_perf:2"]["next_type"] == "group"
    assert by_id["ch8_cert:2"]["next_type"] == "group"

    # Offline without API key -> graceful skip, zero network calls
    monkeypatch.delenv("COMPANY_BID_DEEPSEEK_API_KEY", raising=False)
    untouched, offline_meta = clean_room.clean_bid_docs(docs, root=tmp_path)
    assert offline_meta["status"] == "skipped_no_credential"
    assert untouched == docs

    # Stubbed LLM caller returning valid + invalid (hallucinated rewrite) actions
    calls = {"count": 0}

    def fake_caller(cands):
        calls["count"] += 1
        return [
            {"id": "ch5_bond:1", "action": "drop", "reason": "含内部描述且有现存锚签"},
            {"id": "ch8_cert:1", "action": "strip_clause", "reason": "删内部括号",
             "cleaned_text": "本部分附具企业营业执照原件扫描件。"},
            {"id": "ch8_cert:2", "action": "strip_clause", "reason": "尝试编造新数字应被拦截",
             "cleaned_text": "证书编号：D999999999；新增编造条款。"},
            {"id": "ch10_perf:1", "action": "wrap_todo", "reason": "经办核对提醒",
             "todo_level": 1, "todo_text": "以下拟派项目经理业绩均为阴保类，请经办按招标资格口径核对删留"},
            {"id": "ch10_perf:2", "action": "drop", "reason": "扫描件前冗余摘要"},
            {"id": "ch11_credit:1", "action": "drop", "reason": "倒抄招标条款与评委备注"},
            # Even if LLM tried to drop protected formal commitment line, safety gate rejects it
            {"id": "ch11_credit:3", "action": "drop", "reason": "误删正式承诺"},
        ], {"model": "deepseek-flash", "cost_cny": "0.003"}

    cleaned, meta = clean_room.clean_bid_docs(docs, root=tmp_path, llm_caller=fake_caller)
    assert meta["status"] == "applied"
    assert meta["cache_hit"] is False
    assert calls["count"] == 1
    assert (tmp_path / "clean-room-audit.private.json").is_file()

    bid_map = dict(cleaned["bid"])
    # ch5_bond:1 had 【待办-P3-#3】, so drop was converted into anchor-preserving wrap_todo instead of deleting anchor!
    assert "【待办-P3-#3：" in bid_map["ch5_bond"][1]["text"]
    # ch8_cert:1 deletion-only strip_clause applied; ch8_cert:2 hallucinated rewrite REJECTED!
    assert bid_map["ch8_cert"][1]["text"] == "本部分附具企业营业执照原件扫描件。"
    assert bid_map["ch8_cert"][2]["text"] == "证书编号：D237011892；有效期至：2029-07-19。对应采购公告2.2（1）资质要求。"
    # ch10_perf:1 wrapped as red-yellow P1 TODO; ch10_perf:2 dropped; group preserved!
    assert bid_map["ch10_perf"][1]["text"] == "【待办-P1：以下拟派项目经理业绩均为阴保类，请经办按招标资格口径核对删留】"
    assert bid_map["ch10_perf"][2]["type"] == "group"
    # ch11_credit:1 dropped; formal commitment letter preserved intact!
    assert [b["text"] for b in bid_map["ch11_credit"] if b["type"] == "p"] == [
        "致：国家管网湖南分公司",
        "我方承诺近三年无重大违法违规记录。",
        "响应人（盖章）：青岛雅合科技发展有限公司",
    ]

    # Second call with identical docs MUST hit SHA-256 cache (0 extra LLM calls!)
    cleaned2, meta2 = clean_room.clean_bid_docs(docs, root=tmp_path, llm_caller=fake_caller)
    assert meta2["cache_hit"] is True
    assert calls["count"] == 1
    assert cleaned2 == cleaned


# ---------------------------------------------------------------------------
# 4. Company Letter Templates library, Word renderer, extractor & MCP tool
# ---------------------------------------------------------------------------


def test_letter_templates_defaults_sample_docx_and_extractor(tmp_path: Path):
    assert len(DEFAULT_LETTER_TEMPLATES) >= 8
    ids = [t["template_id"] for t in DEFAULT_LETTER_TEMPLATES]
    assert len(ids) == len(set(ids))
    assert "confidentiality_commitment" in ids
    assert "pm_no_ongoing_projects" in ids
    assert "no_wage_arrears" in ids

    # Validate Pydantic models
    created = LetterTemplateCreate(
        title="测试廉洁承诺书",
        category="保密与廉洁",
        trigger_hint="格式自拟时使用",
        body_text="我方承诺严格遵守廉洁自律要求，绝不行贿受贿。",
    )
    assert created.title == "测试廉洁承诺书"
    patch = LetterTemplatePatch(enabled=False)
    assert patch.enabled is False

    # Render real sample DOCX and verify content + Songti + signoff right-indent
    blob, filename = render_letter_template_sample_docx(
        LetterTemplateSampleRequest(
            title="保密承诺书",
            salutation="致：{{采购人名称}}",
            body_text="我方参加{{项目名称}}（{{项目编号}}），严守贵司商业秘密。\n特此承诺！",
            signoff_lines=["响应人（盖章）：{{响应人名称}}", "法定代表人（签字）：", "____年__月__日"],
            company_name="青岛雅合科技发展有限公司",
        )
    )
    assert filename.endswith(".docx")
    doc = Document(BytesIO(blob))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "保密承诺书" in all_text
    assert "青岛雅合科技发展有限公司" in all_text
    assert "{{采购人名称}}" not in all_text

    # Extractor cleanly parses the saved DOCX
    sample_path = tmp_path / "sample_letter.docx"
    sample_path.write_bytes(blob)
    digest = extract_docx_letter_text(sample_path, filename="sample_letter.docx")
    assert digest["stats"]["paragraphs"] >= 5
    assert any("保密承诺书" in p for p in digest["paragraphs"])


def test_knowledge_exposes_letter_template_index_and_on_demand_tool(tmp_path: Path):
    # Minimal valid frozen manifest with letter_templates binding
    facts_path = tmp_path / "facts.json"
    facts_path.write_text("[]", encoding="utf-8")
    ocr_path = tmp_path / "ocr.json"
    ocr_path.write_text("[]", encoding="utf-8")
    lt_path = tmp_path / "letter-templates.private.json"
    lt_payload = [
        {
            "template_id": t["template_id"],
            "title": t["title"],
            "category": t["category"],
            "bid_types": t["bid_types"],
            "trigger_hint": t["trigger_hint"],
            "when_to_skip": t["when_to_skip"],
            "salutation": t["salutation"],
            "body_text": t["body_text"],
            "signoff_lines": t["signoff_lines"],
            "adapt_notes": t["adapt_notes"],
        }
        for t in DEFAULT_LETTER_TEMPLATES[:3]
    ]
    lt_bytes = json.dumps(lt_payload, ensure_ascii=False).encode("utf-8")
    lt_path.write_bytes(lt_bytes)

    import hashlib
    def _bind(p: Path):
        raw = p.read_bytes()
        return {"path": str(p), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}

    # Build a minimal DOCX main tender so Knowledge.__init__ succeeds with zero PDF-lib assumptions
    docx_path = tmp_path / "tender.docx"
    tdoc = Document()
    tdoc.add_paragraph("测试招标文件第一章")
    tdoc.save(str(docx_path))

    manifest = {
        "schema_version": 1,
        "main_tender": {"format": "docx", "source_id": "tender-1"},
        "pdf": None,
        "pdfs": [],
        "docx": [{"source_id": "tender-1", "title": "tender.docx", **_bind(docx_path)}],
        "xlsx": [],
        "groups": [],
        "evidence": [],
        "unread_supplements": [],
        "company": {"name": "青岛雅合科技发展有限公司"},
        "facts": _bind(facts_path),
        "ocr": _bind(ocr_path),
        "letter_templates": _bind(lt_path),
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    k = knowledge.Knowledge(manifest_path)
    summary = k._archive_summary()
    assert "letter_template_index" in summary
    idx = summary["letter_template_index"]
    assert idx["precedence_rule"] == LETTER_PRECEDENCE_RULE_ZH
    assert [t["template_id"] for t in idx["templates"]] == [
        "confidentiality_commitment", "pm_no_ongoing_projects", "no_wage_arrears"
    ]
    # Index must remain compact (no full body_text in archive summary)
    assert all("body_text" not in t for t in idx["templates"])

    # On-demand fetch returns full body_text and unknown_template_ids cleanly
    fetched = k._letter_templates(template_ids=["confidentiality_commitment", "nonexistent_tpl"])
    assert len(fetched["templates"]) == 1
    assert fetched["templates"][0]["template_id"] == "confidentiality_commitment"
    assert "保密承诺" in fetched["templates"][0]["body_text"]
    assert fetched["unknown_template_ids"] == ["nonexistent_tpl"]

    # Tool spec registered in tool_specs()
    spec_names = {s["name"] for s in knowledge.tool_specs()}
    assert "bid_company_letter_templates" in spec_names


# ---------------------------------------------------------------------------
# 4. DOCX OOXML TextBox exposure & duplicate paste-box guard
# ---------------------------------------------------------------------------


def test_docx_textbox_frames_exposure_dedup_and_duplicate_grid_guard(tmp_path: Path):
    from docx.oxml import parse_xml

    doc = Document()
    doc.add_paragraph("法定代表人身份证明")
    p = doc.add_paragraph()
    # Embed an AlternateContent with identical Choice & Fallback w:txbxContent + a second box
    ns = (
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
        'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
        'xmlns:v="urn:schemas-microsoft-com:vml" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"'
    )
    box_xml = f"""
    <w:r {ns}>
      <mc:AlternateContent>
        <mc:Choice Requires="wps">
          <w:drawing>
            <wp:inline>
              <a:graphic><a:graphicData><wps:wsp><wps:txbx>
                <w:txbxContent><w:p><w:r><w:t>法定代表人身份证正面（国徽面）</w:t></w:r></w:p></w:txbxContent>
              </wps:txbx></wps:wsp></a:graphicData></a:graphic>
            </wp:inline>
          </w:drawing>
        </mc:Choice>
        <mc:Fallback>
          <w:pict><v:shape><v:textbox>
            <w:txbxContent><w:p><w:r><w:t>法定代表人身份证正面（国徽面）</w:t></w:r></w:p></w:txbxContent>
          </v:textbox></v:shape></w:pict>
        </mc:Fallback>
      </mc:AlternateContent>
      <w:pict><v:shape><v:textbox>
        <w:txbxContent><w:p><w:r><w:t>法定代表人身份证反面（人像面）</w:t></w:r></w:p></w:txbxContent>
      </v:textbox></v:shape></w:pict>
    </w:r>
    """
    p._p.append(parse_xml(box_xml))
    doc.add_paragraph("投标人：____（盖单位章）")

    buf = BytesIO()
    doc.save(buf)
    raw_bytes = buf.getvalue()

    blocks = knowledge.Knowledge._docx_blocks(raw_bytes)
    assert blocks[1]["type"] == "paragraph"
    assert blocks[1]["text"] == ""
    assert blocks[1]["textbox_frames"] == [
        "法定代表人身份证正面（国徽面）",
        "法定代表人身份证反面（人像面）",
    ]
    fake_k = SimpleNamespace(
        main_tender={"format": "docx", "source_id": "t1"},
        docx_rows={"t1": {"title": "tender.docx", "role": "tender"}},
        docx_blocks={"t1": blocks},
        _docx_source=lambda sid: sid,
    )
    list_view = knowledge.Knowledge._docx_view(fake_k, source_id="t1", offset=0, limit=10)
    assert list_view["items"][1]["textbox_frames"] == blocks[1]["textbox_frames"]
    assert "[原件文本框]" in list_view["items"][1]["preview"]

    # Guardrail check: placeholder-only image_grid in same chapter triggers duplicate_paste_box_grid
    loaded = SimpleNamespace(
        main_tender={"format": "docx", "source_id": "t1"},
        docx_rows={"t1": {"title": "tender.docx", "role": "tender"}},
        docx_blocks={"t1": blocks},
        tender_docx_bytes=lambda sid: raw_bytes,
        docx_section_blocks=lambda sid, sb, eb: {
            "source_id": sid, "start_block": sb, "end_block": eb,
            "blocks": blocks[sb - 1:eb],
        },
    )
    docs_dup = {
        "bid": [(
            "ch2_legal",
            [
                {"type": "heading", "level": 1, "text": "二、法定代表人身份证明"},
                {"type": "source_section", "source_id": "t1", "start_block": 1, "end_block": 3},
                {
                    "type": "image_grid", "columns": 2,
                    "cells": [
                        {"label": "正面", "placeholder": "【待办-P2：粘贴正面】"},
                        {"label": "反面", "placeholder": "【待办-P2：粘贴反面】"},
                    ],
                },
            ],
        )]
    }
    findings_dup: list[dict] = []
    guardrail._check_docx_response_tables(loaded, docs_dup, findings_dup)
    assert any(f["rule"] == "duplicate_paste_box_grid" for f in findings_dup)

    # Removing the redundant empty grid -> 0 duplicate findings
    docs_clean = {"bid": [("ch2_legal", docs_dup["bid"][0][1][:2])]}
    findings_clean: list[dict] = []
    guardrail._check_docx_response_tables(loaded, docs_clean, findings_clean)
    assert not any(f["rule"] == "duplicate_paste_box_grid" for f in findings_clean)

    # An image_grid that mounts a REAL evidence scan is NOT flagged as an empty duplicate placeholder
    docs_real_img = {
        "bid": [(
            "ch2_legal",
            [
                docs_dup["bid"][0][1][0],
                docs_dup["bid"][0][1][1],
                {
                    "type": "image_grid", "columns": 2,
                    "cells": [
                        {"label": "正面", "evidence_id": "ev_id_front"},
                        {"label": "反面", "evidence_id": "ev_id_back"},
                    ],
                },
            ],
        )]
    }
    findings_real: list[dict] = []
    guardrail._check_docx_response_tables(loaded, docs_real_img, findings_real)
    assert not any(f["rule"] == "duplicate_paste_box_grid" for f in findings_real)


# ---------------------------------------------------------------------------
# 5. Cloned source_section typography normalization & table missing-font cleanup
# ---------------------------------------------------------------------------


def test_cloned_source_section_typography_and_table_missing_font_cleanup():
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from company_bid.models import DocumentStyle

    src = Document()
    # Set obscure missing font + 10.5pt + 1.31x spacing on Normal style (mirrors real tender DOCX)
    normal_el = src.styles["Normal"]._element
    n_ppr = normal_el.get_or_add_pPr()
    n_sp = n_ppr.get_or_add_spacing()
    n_sp.set(qn("w:line"), "315")
    n_sp.set(qn("w:lineRule"), "auto")
    n_rpr = normal_el.get_or_add_rPr()
    n_rf = n_rpr.get_or_add_rFonts()
    for a in ("ascii", "hAnsi", "eastAsia", "cs"):
        n_rf.set(qn(f"w:{a}"), "方正仿宋简体")
    n_sz = OxmlElement("w:sz")
    n_sz.set(qn("w:val"), "21")
    n_rpr.append(n_sz)

    # P1: Centered large letter title (18pt bold)
    p_title = src.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_title = p_title.add_run("保密承诺书")
    r_title.bold = True
    r_t_rpr = r_title._r.get_or_add_rPr()
    r_t_sz = OxmlElement("w:sz")
    r_t_sz.set(qn("w:val"), "36")
    r_t_rpr.append(r_t_sz)
    r_t_rf = r_t_rpr.get_or_add_rFonts()
    r_t_rf.set(qn("w:eastAsia"), "方正小标宋简体")

    # P2: Body clause with explicit firstLine indent & obscure font
    p_body = src.add_paragraph()
    p_body._p.get_or_add_pPr().get_or_add_ind().set(qn("w:firstLine"), "480")
    r_body = p_body.add_run("1. 我方严格遵守招标文件保密规定。")
    r_b_rpr = r_body._r.get_or_add_rPr()
    r_b_rf = r_b_rpr.get_or_add_rFonts()
    r_b_rf.set(qn("w:eastAsia"), "方正仿宋简体")
    r_b_sz = OxmlElement("w:sz")
    r_b_sz.set(qn("w:val"), "21")
    r_b_rpr.append(r_b_sz)

    # P3: Signoff line with right-shifted left indent & underline
    p_sign = src.add_paragraph()
    p_sign._p.get_or_add_pPr().get_or_add_ind().set(qn("w:left"), "4200")
    r_sign = p_sign.add_run("投标人：____（盖单位章）")
    r_sign.underline = True

    # Table with compact 9pt (sz=18) & obscure font
    tbl = src.add_table(rows=2, cols=2)
    cell_r = tbl.cell(0, 0).paragraphs[0].add_run("序号")
    c_rpr = cell_r._r.get_or_add_rPr()
    c_rpr.get_or_add_rFonts().set(qn("w:eastAsia"), "方正仿宋简体")
    c_sz = OxmlElement("w:sz")
    c_sz.set(qn("w:val"), "18")
    c_rpr.append(c_sz)

    buf = BytesIO()
    src.save(buf)
    raw = buf.getvalue()
    blocks = knowledge.Knowledge._docx_blocks(raw)

    target = Document()
    style = DocumentStyle()
    sec_info = {"source_id": "t1", "start_block": 1, "end_block": 3, "blocks": blocks[:3]}
    draft._copy_docx_section(
        target,
        {"type": "source_section", "source_id": "t1", "start_block": 1, "end_block": 3,
         "edits": [["____", "青岛雅合科技发展有限公司"]]},
        Document(BytesIO(raw)),
        sec_info,
        style=style,
    )
    tbl_native = {**blocks[3], "fillable_slots": []}
    draft._copy_docx_table(
        target,
        {"type": "source_table", "source_id": "t1", "block": 4},
        Document(BytesIO(raw)),
        tbl_native,
        style=style,
    )

    paras = target.paragraphs
    # Centered title: keeps 36 (18pt), font normalized to 宋体, stays centered
    t_run = paras[0].runs[0]
    assert t_run._r.find(f"./{qn('w:rPr')}/{qn('w:sz')}").get(qn("w:val")) == "36"
    assert t_run._r.find(f"./{qn('w:rPr')}/{qn('w:rFonts')}").get(qn("w:eastAsia")) == "宋体"
    assert paras[0].alignment == WD_ALIGN_PARAGRAPH.CENTER

    # Body paragraph: normalized to 宋体 24 (12pt) & 1.5x (360 auto), preserves firstLine=480
    b_run = paras[1].runs[0]
    assert b_run._r.find(f"./{qn('w:rPr')}/{qn('w:sz')}").get(qn("w:val")) == "24"
    assert b_run._r.find(f"./{qn('w:rPr')}/{qn('w:rFonts')}").get(qn("w:eastAsia")) == "宋体"
    b_sp = paras[1]._p.find(f"./{qn('w:pPr')}/{qn('w:spacing')}")
    assert b_sp.get(qn("w:line")) == "360" and b_sp.get(qn("w:lineRule")) == "auto"
    assert paras[1]._p.find(f"./{qn('w:pPr')}/{qn('w:ind')}").get(qn("w:firstLine")) == "480"

    # Signoff paragraph: preserves left=4200 indent & underline while normalized to 12pt 宋体
    assert "青岛雅合科技发展有限公司" in paras[2].text
    assert paras[2]._p.find(f"./{qn('w:pPr')}/{qn('w:ind')}").get(qn("w:left")) == "4200"
    assert any(r.underline for r in paras[2].runs)

    # Cloned table: obscure font replaced with 宋体, compact 9pt (sz=18) preserved!
    cloned_cell_r = target.tables[0].cell(0, 0).paragraphs[0].runs[0]._r
    assert cloned_cell_r.find(f"./{qn('w:rPr')}/{qn('w:sz')}").get(qn("w:val")) == "18"
    assert cloned_cell_r.find(f"./{qn('w:rPr')}/{qn('w:rFonts')}").get(qn("w:eastAsia")) == "宋体"
    # Zero remaining obscure 方正 fonts anywhere in body or copied styles
    full_xml = target.element.body.xml + target.styles.element.xml
    assert "方正仿宋简体" not in full_xml
    assert "方正小标宋简体" not in full_xml


# ---------------------------------------------------------------------------
# 6. H1 inline pagination + continuous Chinese dash blanks + LLM template-edit verdict
# ---------------------------------------------------------------------------


def test_inline_h1_business_chapter_pagination(tmp_path: Path):
    out = tmp_path / "bid.docx"
    chapters = [
        ("ch10_misc", [
            {"type": "heading", "level": 1, "text": "十、其他材料"},
            {"type": "p", "text": "本章正文内容。"},
            {"type": "heading", "level": 1, "text": "十一、补充说明"},
            {"type": "p", "text": "第二章正文内容。"},
        ]),
    ]
    draft._render("bid", chapters, out, "测试招标项目")
    rendered = Document(str(out))
    p_map = {p.text.strip(): p for p in rendered.paragraphs if p.text.strip()}
    assert p_map["十一、补充说明"].paragraph_format.page_break_before is True


def test_chinese_dash_blanks_and_llm_template_edit_verdict_flow(tmp_path: Path, monkeypatch):
    # 1) Continuous Chinese dash/rule blank lines pass 0ms fast deterministic check
    assert draft._validate_template_edit(
        "投标人：——————（盖单位章）",
        "投标人：青岛雅合科技发展有限公司（盖单位章）",
    ) is True
    assert draft._validate_template_edit(
        "项目编号：──────",
        "项目编号：BF-2026-001",
    ) is True

    # 2) Non-blank example cell still fails offline deterministic check
    with pytest.raises(ValueError):
        draft._validate_template_edit("示例：商务第2页", "营业执照（第 [[page:a_lic]] 页）")

    # 3) Scoped credential file activates BOTH clean_room._resolve_api_key & template semantic audit
    key_file = tmp_path / ".semantic-audit.key"
    key_file.write_text("sk-synthetic-audit-only", encoding="utf-8")
    monkeypatch.delenv("COMPANY_BID_DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DSH_BID_SEMANTIC_AUDIT_CREDENTIAL_FILE", str(key_file))
    assert clean_room._resolve_api_key() == "sk-synthetic-audit-only"
    assert clean_room.has_semantic_audit_credential() is True

    # Build a tender DOCX with one review-index table containing an example cell & a fixed validity cell
    src = Document()
    src.add_paragraph("第六章 投标文件格式")
    tbl = src.add_table(rows=3, cols=2)
    tbl.cell(0, 0).text = "评审项"
    tbl.cell(0, 1).text = "响应位置"
    tbl.cell(1, 0).text = "营业执照"
    tbl.cell(1, 1).text = "示例：商务第2页"
    tbl.cell(2, 0).text = "投标有效期"
    tbl.cell(2, 1).text = "120日历天"
    buf = BytesIO()
    src.save(buf)
    raw = buf.getvalue()
    blocks = knowledge.Knowledge._docx_blocks(raw)

    loaded = SimpleNamespace(
        main_tender={"format": "docx", "source_id": "t1"},
        docx_rows={"t1": {"title": "tender.docx", "role": "tender"}},
        docx_blocks={"t1": blocks},
        tender_docx_bytes=lambda sid: raw,
        docx_table_block=lambda sid, n: {**blocks[n - 1], "fillable_slots": []},
    )

    calls = {"n": 0}

    def fake_audit_caller(items):
        calls["n"] += 1
        verdicts = []
        for it in items:
            if "示例" in it["before"]:
                verdicts.append({"id": it["id"], "decision": "allow", "reason": "替换模板示范页码提示为真实跳转链接"})
            else:
                verdicts.append({"id": it["id"], "decision": "reject", "reason": "擅自修改招标固定的投标有效期120日历天"})
        return verdicts, {"model": "deepseek-chat", "cost_cny": "0.0012"}

    # Patch clean_room._call_deepseek_template_audit via monkeypatch on audit_template_edits
    orig_audit = clean_room.audit_template_edits
    monkeypatch.setattr(
        clean_room,
        "audit_template_edits",
        lambda pending, *, root=None, llm_caller=None: orig_audit(pending, root=root, llm_caller=fake_audit_caller),
    )

    # Case A: Legitimate example cell replacement -> allowed & approved hash unlocks render!
    docs_allow = {
        "bid": [(
            "ch_idx",
            [
                {"type": "heading", "level": 1, "text": "评审索引表", "anchor": "a_lic"},
                {
                    "type": "source_table", "source_id": "t1", "block": 2,
                    "cell_edits": [[1, 1, "示例：商务第2页", "营业执照（第 [[page:a_lic]] 页）"]],
                },
            ],
        )]
    }
    findings_allow: list[dict] = []
    approved: set[str] = set()
    guardrail._check_docx_response_tables(loaded, docs_allow, findings_allow, root=tmp_path, approved_hashes=approved)
    assert not any(f["rule"] == "docx_source_table_invalid" for f in findings_allow)
    assert len(approved) == 1
    assert calls["n"] == 1
    assert (tmp_path / "template-audit.private.json").is_file()

    # Re-running with same edits hits SHA-256 cache (zero extra LLM calls)
    findings_cached: list[dict] = []
    approved_cached: set[str] = set()
    guardrail._check_docx_response_tables(loaded, docs_allow, findings_cached, root=tmp_path, approved_hashes=approved_cached)
    assert calls["n"] == 1
    assert approved_cached == approved

    # Rendering with approved_edits succeeds and writes the real cell text!
    target_doc = Document()
    draft._copy_docx_table(
        target_doc, docs_allow["bid"][0][1][1], Document(BytesIO(raw)), {**blocks[1], "fillable_slots": []},
        approved_edits=approved,
    )
    assert "营业执照" in target_doc.tables[0].cell(1, 1).text

    # Case B: Tampering with fixed validity "120日历天" -> "90日历天" -> REJECTED with LLM reason!
    docs_tamper = {
        "bid": [(
            "ch_idx",
            [
                {"type": "heading", "level": 1, "text": "评审索引表"},
                {
                    "type": "source_table", "source_id": "t1", "block": 2,
                    "cell_edits": [[2, 1, "120日历天", "90日历天"]],
                },
            ],
        )]
    }
    findings_tamper: list[dict] = []
    approved_tamper: set[str] = set()
    guardrail._check_docx_response_tables(loaded, docs_tamper, findings_tamper, root=tmp_path, approved_hashes=approved_tamper)
    assert not approved_tamper
    assert any(f["rule"] == "docx_source_table_invalid" and "120日历天" in f["issue"] for f in findings_tamper)

    # Case C: Transport error fails CLOSED (never lets unverified edits through)
    def broken_caller(_items):
        raise RuntimeError("network_down")

    verdicts_err, summary_err = orig_audit(
        [{"id": "e1", "location": "cell", "before": "示例：商务第2页", "after": "改后"}],
        root=tmp_path / "err",
        llm_caller=broken_caller,
    )
    assert summary_err["status"] == "error_fail_closed"
    assert verdicts_err["e1"]["decision"] == "reject"


# ---------------------------------------------------------------------------
# 7. Universal adjacent blank/underline filler trimming & right-aligned signoff break
# ---------------------------------------------------------------------------


def test_surgical_edit_absorbs_adjacent_blank_and_underscore_filler():
    from company_bid.models import DocumentStyle

    src = Document()
    src.add_paragraph("投标人：                           （盖单位章）")
    src.add_paragraph("修改__________________（项目名称）招标项目投标文件。")
    buf = BytesIO()
    src.save(buf)
    raw = buf.getvalue()
    blocks = knowledge.Knowledge._docx_blocks(raw)

    target = Document()
    sec_info = {"source_id": "t1", "start_block": 1, "end_block": 2, "blocks": blocks}
    draft._copy_docx_section(
        target,
        {
            "type": "source_section", "source_id": "t1", "start_block": 1, "end_block": 2,
            "edits": [
                [1, "投标人：", "投标人：青岛雅合科技发展有限公司"],
                [2, "（项目名称）", "管道外腐蚀试片服务项目"],
            ],
        },
        Document(BytesIO(raw)),
        sec_info,
        style=DocumentStyle(),
    )
    p0 = target.paragraphs[0].text
    p1 = target.paragraphs[1].text
    # Trailing 27 spaces must be trimmed proportionally (leaving only a short cushion, NOT 27 spaces)
    assert p0.startswith("投标人：青岛雅合科技发展有限公司")
    assert p0.endswith("（盖单位章）")
    gap_between = p0.removeprefix("投标人：青岛雅合科技发展有限公司").removesuffix("（盖单位章）")
    assert 1 <= len(gap_between) <= 5
    # Preceding 18 underscores before (项目名称) must be absorbed completely
    assert p1 == "修改管道外腐蚀试片服务项目招标项目投标文件。"


def test_consecutive_right_aligned_signed_letters_paginate_cleanly(tmp_path: Path):
    out = tmp_path / "letters.docx"
    chapters = [
        ("ch10_commit", [
            {"type": "heading", "level": 1, "text": "10、承诺书"},
            {"type": "heading", "level": 2, "text": "10.4 无重大质量、安全、环境事故承诺书"},
            {"type": "p", "text": "致：招标人"},
            {"type": "p", "text": "我方承诺近三年无重大事故。"},
            {"type": "p", "align": "right", "text": "投标人：青岛雅合科技发展有限公司（盖单位章）"},
            {"type": "p", "align": "right", "text": "法定代表人或其委托代理人：＿＿＿＿＿＿（签字）"},
            {"type": "p", "align": "right", "text": "____年__月__日"},
            {"type": "heading", "level": 2, "text": "10.5 现场工作人员不可替换承诺书"},
            {"type": "p", "text": "致：招标人"},
            {"type": "p", "text": "我方承诺固定现场人员不随意更换。"},
            {"type": "p", "align": "right", "text": "投标人：青岛雅合科技发展有限公司（盖单位章）"},
            {"type": "p", "align": "right", "text": "____年__月__日"},
        ]),
    ]
    draft._render("bid", chapters, out, "测试项目")
    doc = Document(str(out))
    p_map = {p.text.strip(): p for p in doc.paragraphs if p.text.strip()}
    assert p_map["10.5 现场工作人员不可替换承诺书"].paragraph_format.page_break_before is True


