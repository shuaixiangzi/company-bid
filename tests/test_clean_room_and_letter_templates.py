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
