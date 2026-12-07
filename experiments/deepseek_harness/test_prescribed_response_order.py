"""Unit tests for generic prescribed-response-order and continuation-H1 guardrails."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from experiments.deepseek_harness import guardrail, knowledge


def _heading(text: str, level: int = 1) -> dict:
    return {"type": "heading", "level": level, "text": text}


def _pdf_knowledge(pages: list[tuple[int, str]], *, docx: dict | None = None):
    return SimpleNamespace(
        pdf_row={"source_id": "tender-main"},
        tender_pages=lambda: (("tender-main", num, text) for num, text in pages),
        docx_rows={},
        docx_blocks=docx or {},
    )


def _docx_knowledge(blocks: list[dict], *, source_id: str = "tender-docx", title: str = "采购文件.docx"):
    return SimpleNamespace(
        pdf_row=None,
        tender_pages=lambda: iter(()),
        docx_rows={source_id: {"source_id": source_id, "title": title}},
        docx_blocks={source_id: blocks},
    )


def test_pdf_toc_plus_trailing_format_catches_leading_extra_shift_and_continuation():
    pages = [
        (12, "(6)响应文件格式;\n(7)其他资料。"),
        (29, "第五章 响应文件要求及格式\n1.响应文件的组成"),
        (32, "目 录\n1. 法人代表授权书\n2. 公司基本情况\n3. 报价表\n4. 分项报价表\n5. 商务条款偏离表\n- 32 -"),
        (33, "1 法人代表授权书\n法定代表人授权委托书"),
        (36, "4 分项报价明细表\n不含税报价"),
        (38, "6 承诺函\n我公司郑重承诺:"),
        (40, "第六章 合同条款\n第一条 技术服务范围"),
    ]
    lk = _pdf_knowledge(pages)

    prescribed = guardrail._extract_prescribed_response_items(lk)
    assert [(it["printed_num"], it["title"]) for it in prescribed] == [
        (1, "法人代表授权书"),
        (2, "公司基本情况"),
        (3, "报价表"),
        (4, "分项报价表"),
        (5, "商务条款偏离表"),
        (6, "承诺函"),
    ]
    assert "分项报价明细表" in prescribed[3]["aliases"]

    bad_docs = {
        "bid": [
            ("cover", [_heading("投标文件")]),
            ("toc", [_heading("目　录"), {"type": "toc"}]),
            ("index", [_heading("评审索引")]),
            ("resp", [_heading("第1章 响应函")]),
            ("price_rule", [_heading("第2章 报价说明与评审规则")]),
            ("contract", [_heading("第3章 合同条款响应与商务承诺")]),
            ("auth", [_heading("第4章 法人代表授权书（响应文件格式1）")]),
            ("profile", [_heading("第5章 公司基本情况（响应文件格式2）")]),
            ("price", [_heading("第6章 报价表（响应文件格式3）")]),
            ("detail", [_heading("第7章 分项报价明细表（响应文件格式4）")]),
            ("biz", [_heading("第8章 商务条款偏离表（响应文件格式5）")]),
            ("biz_cont", [_heading("第8章 商务条款偏离表（续一）")]),
            ("commit", [_heading("第9章 承诺函（响应文件格式6）")]),
        ]
    }
    findings = []
    guardrail._check_prescribed_response_order(bad_docs, lk, findings)
    rules = [f["rule"] for f in findings]
    assert "continuation_chapter_h1" in rules
    assert "prescribed_response_order" in rules
    assert "prescribed_response_number_mismatch" in rules
    assert guardrail.rule_tier("prescribed_response_order") == "soft_high_risk"
    assert guardrail.rule_tier("prescribed_response_number_mismatch") == "soft_high_risk"
    assert guardrail.rule_tier("continuation_chapter_h1") == "soft_warning"

    good_docs = {
        "bid": [
            ("cover", [_heading("投标文件")]),
            ("toc", [_heading("目录"), {"type": "toc"}]),
            ("index", [_heading("评审索引")]),
            ("auth", [_heading("1 法人代表授权书")]),
            ("profile", [_heading("2 公司基本情况")]),
            ("price", [_heading("3 报价表"), _heading("3.1 报价口径与评审规则说明", 2)]),
            ("detail", [_heading("4 分项报价明细表")]),
            ("biz", [_heading("5 商务条款偏离表")]),
            ("commit", [_heading("6 承诺函")]),
            ("other", [_heading("7 其他资料（如有）")]),
        ]
    }
    good_findings = []
    guardrail._check_prescribed_response_order(good_docs, lk, good_findings)
    assert good_findings == []


def test_out_of_order_and_interleaved_chapters_are_caught():
    pages = [
        (45, "第六章 响应文件格式"),
        (48, "一、投标函\n(采购人名称):"),
        (49, "二、法定代表人身份证明\n供应商名称:"),
        (50, "三、授权委托书\n本人"),
        (51, "四、报价一览表\n项目名称:"),
        (52, "五、资格审查资料\n注:"),
    ]
    lk = _pdf_knowledge(pages)
    docs = {
        "bid": [
            ("toc", [_heading("目录"), {"type": "toc"}]),
            ("c1", [_heading("一、投标函")]),
            ("c2", [_heading("二、报价一览表")]),
            ("extra", [_heading("自编商务说明")]),
            ("c3", [_heading("三、法定代表人身份证明")]),
            ("c4", [_heading("四、授权委托书")]),
            ("c5", [_heading("五、资格审查资料")]),
        ]
    }
    findings = []
    guardrail._check_prescribed_response_order(docs, lk, findings)
    order_issues = [f["issue"] for f in findings if f["rule"] == "prescribed_response_order"]
    assert any("次序与采购文件不一致" in msg for msg in order_issues)
    assert any("自编商务说明" in msg for msg in order_issues)


def test_docx_prescribed_toc_and_free_form_tenders():
    blocks = [
        {"block": 1, "type": "paragraph", "style": "Normal", "text": "第七章 响应文件格式"},
        {"block": 2, "type": "paragraph", "style": "Normal", "text": "目 录"},
        {"block": 3, "type": "paragraph", "style": "Normal", "text": "一、响应函及响应函附录"},
        {"block": 4, "type": "paragraph", "style": "Normal", "text": "二、法定代表人身份证明"},
        {"block": 5, "type": "paragraph", "style": "Normal", "text": "三、授权委托书"},
        {"block": 6, "type": "paragraph", "style": "Normal", "text": "四、资格审查资料"},
    ]
    lk = _docx_knowledge(blocks)
    bad = {
        "bid": [
            ("toc", [_heading("目录"), {"type": "toc"}]),
            ("idx", [_heading("评审索引")]),
            ("rules", [_heading("评审规则转录")]),
            ("c1", [_heading("一、响应函及响应函附录")]),
            ("c2", [_heading("二、法定代表人身份证明")]),
            ("c3", [_heading("三、授权委托书")]),
            ("c4", [_heading("四、资格审查资料")]),
        ]
    }
    findings = []
    guardrail._check_prescribed_response_order(bad, lk, findings)
    assert [f["rule"] for f in findings] == ["prescribed_response_order"]
    assert "评审规则转录" in findings[0]["issue"]

    # Tender without a response-format section should produce zero false positives
    free_lk = _pdf_knowledge([(1, "采购邀请书\n一、项目概况"), (2, "二、报价要求")])
    free_findings = []
    guardrail._check_prescribed_response_order(bad, free_lk, free_findings)
    assert free_findings == []


def test_split_cn_heading_and_merged_adjacent_items_produce_zero_false_positives():
    pages = [
        (68, "第六章 投标文件格式"),
        (71, "一、投标函及投标函附录"),
        (73, "二、法定代表人身份证明"),
        (74, "三、授权委托书"),
        (75, "四、投标保证金"),
        (79, "、资格审查材料\n六"),
        (89, "七、服务方案"),
        (90, "九、构成投标文件的其他资料"),
    ]
    lk = _pdf_knowledge(pages)
    docs = {
        "bid": [
            ("toc", [_heading("目录"), {"type": "toc"}]),
            ("idx", [_heading("评审索引")]),
            ("c1", [_heading("第一章 投标函及投标函附录")]),
            ("c2", [_heading("第二章 法定代表人身份证明及授权委托书")]),
            ("c4", [_heading("第四章 投标保证金")]),
            ("c5", [_heading("第五章 资格审查材料")]),
            ("c6", [_heading("第六章 服务方案")]),
            ("c7", [_heading("第七章 构成投标文件的其他资料")]),
        ]
    }
    # Check prescribed extraction captures split "六、资格审查材料" and skipped "八"
    prescribed = guardrail._extract_prescribed_response_items(lk)
    assert [(it["printed_num"], it["seq"], it["title"]) for it in prescribed] == [
        (1, 1, "投标函及投标函附录"),
        (2, 2, "法定代表人身份证明"),
        (3, 3, "授权委托书"),
        (4, 4, "投标保证金"),
        (6, 5, "资格审查材料"),
        (7, 6, "服务方案"),
        (9, 7, "构成投标文件的其他资料"),
    ]
    findings = []
    guardrail._check_prescribed_response_order(docs, lk, findings)
    assert findings == []


@pytest.mark.parametrize(
    ("work_id", "expect_rules"),
    [
        ("e682f1b46a8bd62bb514fdc0", {"continuation_chapter_h1", "prescribed_response_order", "prescribed_response_number_mismatch"}),
        ("51dc70d7622d835d42892a5d", set()),
    ],
)
def test_real_local_drafts_regression(work_id: str, expect_rules: set[str]):
    root = Path(__file__).resolve().parents[2] / ".local" / "local-try" / "store" / "dsh" / work_id
    manifest = root / "manifest.private.local.json"
    db = root / "draft" / "draft.sqlite"
    if not manifest.exists() or not db.exists():
        pytest.skip("local-try sample draft not present")
    lk = knowledge._knowledge(manifest)
    conn = sqlite3.connect(str(db))
    docs: dict[str, list] = {"bid": [], "issues": []}
    for role, key, body in conn.execute("SELECT role, key, body FROM chapters ORDER BY position"):
        parsed = json.loads(body)
        blocks = parsed.get("blocks", parsed) if isinstance(parsed, dict) else parsed
        docs.setdefault(role, []).append((key, blocks))
    conn.close()

    findings = []
    guardrail._check_prescribed_response_order(docs, lk, findings)
    assert {f["rule"] for f in findings} == expect_rules
