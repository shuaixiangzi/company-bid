"""Unit tests for semi-finished business mode, package-level archive retrieval, and zero-cost guardrail."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from reportlab.lib import colors
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Table as PdfTable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import draft
import guardrail
import knowledge
import package_index
import preview


def _make_pdf(text_lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = Canvas(buf, pagesize=(400, 400))
    y = 360
    for line in text_lines:
        c.drawString(20, y, line)
        y -= 20
    c.showPage()
    c.save()
    return buf.getvalue()


def _make_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), (20, 90, 160)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def semi_env(tmp_path, monkeypatch):
    def save(name: str, raw: bytes) -> dict:
        p = tmp_path / name
        p.write_bytes(raw)
        return {"path": str(p), "sha256": hashlib.sha256(raw).hexdigest()}

    png = save("scan.png", _make_png())
    pdf = save("tender.pdf", _make_pdf([
        "Delivery time: 8 weeks after contract signing",
        "Total delivery term: 3 years in annual batches",
        "Performance requirement: at least 1 similar contract since 2023",
    ]))
    facts = save("facts.json", json.dumps([
        {"fact_id": "profile-company_name", "label": "公司名称", "value": "示例科技有限公司", "source_refs": ["S0"]}
    ], ensure_ascii=False).encode("utf-8"))
    ocr = save("ocr.json", json.dumps([
        {"source_sha256": png["sha256"], "image_sha256": png["sha256"], "locator": "full_image",
         "text": "项目验收证明 项目经理：张三 2024年11月20日 验收合格"}
    ], ensure_ascii=False).encode("utf-8"))

    manifest = {
        "schema_version": 1,
        "pdf": {**pdf, "source_id": "T1", "title": "Tender.pdf"},
        "docx": [],
        "groups": [
            {"group_id": "G001", "category": "business_license", "title": "营业执照", "evidence_ids": ["E001"]},
            {"group_id": "G002", "category": "financial_audit", "title": "2025年度审计报告", "evidence_ids": ["E002"]},
            {"group_id": "G003", "category": "performance_contract", "title": "甲管道阴保检测项目", "evidence_ids": ["E003", "E004"]},
            {"group_id": "G004", "category": "performance_contract", "title": "乙恒电位仪采购安装项目", "evidence_ids": ["E005", "E006"]},
            {"group_id": "G005", "category": "personnel_social_security", "title": "张三 · 人员资质", "evidence_ids": ["E007"]},
        ],
        "evidence": [
            {**png, "evidence_id": "E001", "source_id": "S1", "group_id": "G001", "title": "营业执照",
             "description": "营业执照副本", "category": "business_license", "page_index": 1, "mime_type": "image/png"},
            {**png, "evidence_id": "E002", "source_id": "S2", "group_id": "G002", "title": "2025年度审计报告",
             "description": "第1/1页：2025审计报告－资产负债表", "category": "financial_audit", "page_index": 1, "mime_type": "image/png"},
            {**png, "evidence_id": "E003", "source_id": "S3", "group_id": "G003", "title": "甲管道阴保检测项目",
             "description": "第1/2页：甲管道阴保检测项目－合同首页 | 业主/采购单位：甲能源 | 合同金额（万元）：85.5 | 签订年份：2024 | 服务范围/专业：管道阴保有效性检测",
             "category": "performance_contract", "page_index": 1, "mime_type": "image/png"},
            {**png, "evidence_id": "E004", "source_id": "S4", "group_id": "G003", "title": "甲管道阴保检测项目",
             "description": "第2/2页：甲管道阴保检测项目－合同签署页 | 页面/文件角色：合同签署页",
             "category": "performance_contract", "page_index": 2, "mime_type": "image/png"},
            {**png, "evidence_id": "E005", "source_id": "S5", "group_id": "G004", "title": "乙恒电位仪采购安装项目",
             "description": "第1/2页：乙恒电位仪采购安装项目－合同工程内容页 | 业主/采购单位：乙燃气 | 合同金额（万元）：120.0 | 签订年份：2025 | 服务范围/专业：智能恒电位仪设备供货与安装",
             "category": "performance_contract", "page_index": 1, "mime_type": "image/png"},
            {**png, "evidence_id": "E006", "source_id": "S6", "group_id": "G004", "title": "乙恒电位仪采购安装项目",
             "description": "第2/2页：乙恒电位仪采购安装项目－项目验收证明 | 页面/文件角色：项目验收证明",
             "category": "performance_contract", "page_index": 2, "mime_type": "image/png"},
            {**png, "evidence_id": "E007", "source_id": "S7", "group_id": "G005", "title": "张三 · 人员资质",
             "description": "第1/1页：张三 AMPP NACE CP3 阴极保护技术证书 | 人员姓名：张三 | 岗位/专业角色：项目负责人 | 资质/职称等级：高级",
             "category": "personnel_social_security", "page_index": 1, "mime_type": "image/png"},
        ],
        "facts": facts,
        "ocr": ocr,
    }
    m_bind = save("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
    out_dir = tmp_path / "out"
    monkeypatch.setenv("DSH_BID_MANIFEST", m_bind["path"])
    monkeypatch.setenv("DSH_BID_OUTPUT", str(out_dir))
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    knowledge._loaded.cache_clear()
    return tmp_path, manifest, out_dir


def _kcall(name: str, **args) -> dict:
    return json.loads(knowledge.call(name, args)[0]["text"])


def _dwrite(doc: str, key: str, blocks: list[dict], order: int = 1, **extra) -> dict:
    return json.loads(draft.call("draft_write", dict(doc=doc, key=key, order=order, blocks=blocks, **extra))[0]["text"])


@pytest.fixture
def equipment_tender(semi_env):
    """An unrelated procurement with two real PDF grids and a separate contract page."""
    root, manifest, _ = semi_env
    font = "STSong-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    path = root / "equipment.pdf"
    canvas = Canvas(str(path))
    for dimension, criteria in (
        ("商务", [("供货业绩", "8"), ("备件库存", "12")]),
        ("技术", [("接口兼容性", "15"), ("故障诊断", "10")]),
    ):
        canvas.setFont(font, 12)
        canvas.drawString(45, 750, f"{dimension}部分详细评分表")
        rows = [["序号", "评审项目", "评审标准", "标准分"]]
        rows.extend([[str(i), item, "按所列证明评审", score] for i, (item, score) in enumerate(criteria, 1)])
        table = PdfTable(rows, colWidths=[40, 100, 180, 60],
                         style=[("FONTNAME", (0, 0), (-1, -1), font),
                                ("GRID", (0, 0), (-1, -1), 1, colors.black)])
        table.wrapOn(canvas, 500, 600)
        table.drawOn(canvas, 45, 650)
        canvas.showPage()
    canvas.setFont(font, 12)
    for i, line in enumerate(("质量保证承诺书（格式自拟）", "售后服务承诺（格式自拟）", "履约承诺书（格式自拟）",
                              "合同约定：设备验收合格后，质量保证期为18个月。",
                              "质保期内设备存在质量缺陷，供应商应免费修改和改正。")):
        canvas.drawString(45, 750 - i * 25, line)
    canvas.save()
    manifest["pdf"] = {**manifest["pdf"], "path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    knowledge._loaded.cache_clear()
    return root


def _equipment_bid():
    header = ["评审项目", "评审标准", "标准分", "本稿对应位置与页码"]
    return {
        "bid": [
            ("toc", [{"type": "toc"}]),
            ("business_index", [
                {"type": "heading", "text": "商务部分详细评分索引表"},
                {"type": "table", "rows": [header, ["供货业绩", "按所列证明评审", "8", "[[link:proof|供货业绩]] [[page:proof]]"],
                                            ["备件库存", "按所列证明评审", "12", "[[link:proof|备货证明]] [[page:proof]] 缺清单，待补"]]},
            ]),
            ("technical_index", [
                {"type": "heading", "text": "技术部分详细评分索引表"},
                {"type": "table", "rows": [header, ["接口兼容性", "按所列证明评审", "15", "[[link:tech|技术占位]] [[page:tech]]【待办-P1：技术正文待编】"],
                                            ["故障诊断", "按所列证明评审", "10", "[[link:tech|技术占位]] [[page:tech]]【待办-P1：技术正文待编】"]]},
            ]),
            ("proof", [{"type": "heading", "text": "商务证明材料"}]),
            ("tech", [{"type": "heading", "text": "8 技术服务方案"}, {"type": "p", "text": "【待办-P1：技术正文待编】"}]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "P1 请经办决定是否延长质保期。"}])],
    }


@pytest.mark.parametrize(("defect", "missing"), [
    ("both", {"供货业绩", "备件库存", "接口兼容性", "故障诊断"}),
    ("technical", {"接口兼容性", "故障诊断"}),
    ("one_row", {"故障诊断"}), ("static_page", {"故障诊断"}), ("complete", set()),
])
def test_detailed_evaluation_navigation_requires_each_item_and_live_target(equipment_tender, defect, missing):
    docs = _equipment_bid()
    if defect == "both":
        del docs["bid"][1:3]
    elif defect == "technical":
        del docs["bid"][2]
    elif defect == "one_row":
        docs["bid"][2][1][1]["rows"].pop()
    elif defect == "static_page":
        docs["bid"][2][1][1]["rows"][-1][-1] = "第90页"
    review = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")
    assert review["passed"] == (not missing)
    assert review["version"] == guardrail.GUARDRAIL_VERSION
    findings = review["findings"]
    expected_rule = "review_navigation" if defect == "static_page" else "missing_evaluation_index_table"
    assert all(f["rule"] == expected_rule and f["severity"] == "review_navigation" for f in findings)
    assert len(findings) == (2 if defect == "both" else int(bool(missing)))
    reported = " ".join(f["issue"] for f in findings)
    assert {name for name in ("供货业绩", "备件库存", "接口兼容性", "故障诊断") if name in reported} == missing


def test_minimum_price_tender_mentioning_score_forms_does_not_require_navigation(semi_env, monkeypatch):
    monkeypatch.setattr(knowledge._knowledge(), "_page_texts", [
        "简易询比采用最低价法，不设置商务或技术评分。其他采购方式有时使用商务部分详细评分表。",
    ])
    docs = {"bid": [("toc", [{"type": "toc"}]), ("tech", [{"type": "heading", "text": "施工组织设计"},
                                                           {"type": "p", "text": "【待办-P1：技术正文待编】"}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "经办核签报价。"}])]}
    assert guardrail.verify_semi_finished(None, docs, semi_env[2], "简易询比")["passed"]


def test_evaluation_dimensions_on_one_page_produce_separate_findings(semi_env, monkeypatch):
    # Plain text with explicit column boundaries, as returned for a transcribed page.
    page = (
        "商务部分详细评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 备货能力 | 按库存情况评审 | 4\n"
        "技术部分详细评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 兼容性 | 按测试结果评审 | 6"
    )
    monkeypatch.setattr(knowledge._knowledge(), "_page_texts", [page])
    docs = _equipment_bid()
    del docs["bid"][1:3]
    findings = guardrail.verify_semi_finished(None, docs, semi_env[2], "软件设备")["findings"]
    assert {(f["rule"], f["dimension"], f["location"]) for f in findings} == {
        ("missing_evaluation_index_table", dimension, "tender:page:1") for dimension in ("商务", "技术")
    }


def test_merged_evaluation_navigation_infers_dimensions_for_unique_rows(equipment_tender):
    docs = _equipment_bid()
    business = docs["bid"][1][1]
    business[0]["text"] = "详细评审导航表"
    business[1]["rows"].extend(docs["bid"][2][1][1]["rows"][1:])
    del docs["bid"][2]
    review = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")
    assert review["passed"], review["findings"]


def test_merged_navigation_does_not_guess_shared_items_or_override_explicit_dimensions():
    sources = {"商务": {"items": {"服务经验": "服务经验", "备货能力": "备货能力"}},
               "技术": {"items": {"服务经验": "服务经验", "接口设计": "接口设计"}}}
    rows = [["评审项目", "对应页码"], ["服务经验", "[[link:proof|证明]] [[page:proof]]"],
            ["接口设计", "[[link:proof|证明]] [[page:proof]]"]]
    heading = {"type": "heading", "text": "详细评审导航表"}
    docs = {"bid": [("index", [heading, {"type": "table", "rows": rows}]), ("proof", [{"type": "p", "text": "证明"}])]}
    assert guardrail._evaluation_navigation(docs, None, sources) == {("技术", "接口设计")}
    for row, label in zip(rows, ["类别", "商务", "商务"]):
        row.insert(0, label)
    linked = guardrail._evaluation_navigation(docs, None, sources)
    assert ("商务", "服务经验") in linked and ("技术", "接口设计") not in linked


def test_detail_source_scope_accepts_dimensions_and_addresses_bad_rows(equipment_tender, monkeypatch):
    docs = _equipment_bid()
    index = docs["bid"][1][1]
    index[1]["rows"][1][-1] = "[[link:toc|目录]] [[page:toc]]"
    index[1]["rows"].extend(docs["bid"][2][1][1]["rows"][1:])
    for row, dimension in zip(index[1]["rows"], ("部分", "商务", "商务", "技术", "技术")):
        row.insert(0, dimension)
    del docs["bid"][2]
    source = guardrail._evaluation_sources(knowledge._knowledge())
    merged = source["商务"]
    merged["items"].update(source["技术"]["items"])
    monkeypatch.setattr(guardrail, "_evaluation_sources", lambda _: {"详细评审": merged})
    finding, = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")["findings"]
    assert (finding["key"], finding["location"], finding["reason"]) == ("business_index", "block:2:row:2:col:5", "toc_anchor")
    assert "封面" in finding["action"] and "编制说明" in finding["action"]


def test_evaluation_navigation_requires_text_link_and_specific_numbered_target(equipment_tender):
    docs = _equipment_bid()
    rows = docs["bid"][1][1][1]["rows"]
    rows[0] = ["评审细项", *rows[0][1:]]
    rows[1][-1] = "[[page:proof]]"
    rows[2][-1] = "[[link:proof|3.2 备货证明]]（第 [[page:proof]] 页）"
    docs["bid"][3][1].append({"type": "heading", "level": 2, "anchor": "stock", "text": "3.2 备货证明"})
    findings = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")["findings"]
    assert [(f["rule"], f["reason"]) for f in findings] == [
        ("review_navigation", "missing_navigation_fields"), ("review_navigation", "section_anchor_too_broad"),
    ]
    assert "可点击文字链接" in findings[0]["issue"] and "stock" in findings[1]["action"]


def test_evaluation_item_trailing_score_annotation_preserves_business_qualifiers(equipment_tender):
    docs = _equipment_bid()
    for (_, blocks), scores in zip(docs["bid"][1:3], [("（8分）", "(最高12分)"), ("（满分15分）", "（标准分10分）")]):
        for row, suffix in zip(blocks[1]["rows"][1:], scores):
            row[0] += suffix
    review = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")
    assert review["passed"], review["findings"]
    assert guardrail._evaluation_item_name("1. 供货业绩（境内）（最高 1.5 分）") == "供货业绩(境内)"
    assert guardrail._evaluation_item_name("供货业绩（至少8分入围）") == "供货业绩(至少8分入围)"


def test_navigation_needs_a_response_location(equipment_tender):
    docs = _equipment_bid()
    for _, blocks in docs["bid"][1:3]:
        for row in blocks[1]["rows"][1:]:
            row[-1] = "[[page:toc]]"
    findings = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")["findings"]
    assert {f["matched"] for f in findings} == {"供货业绩", "备件库存", "接口兼容性", "故障诊断"}
    assert all(f["rule"] == "review_navigation" and f["reason"] == "toc_anchor" for f in findings)


@pytest.mark.parametrize("title", ["质量保证承诺书", "售后服务承诺", "履约承诺书"])
@pytest.mark.parametrize("has_draft", [False, True])
def test_self_drafted_mandatory_commitments_need_substance(equipment_tender, title, has_draft):
    docs = _equipment_bid()
    blocks = [{"type": "heading", "level": 1, "text": f"第九章 {title}"},
              {"type": "p", "text": "（格式自拟，须由授权代表签字并加盖公章）"}]
    if has_draft:
        blocks.extend([
            {"type": "p", "text": "致采购人：就本次设备供货项目，我方承诺如下。"},
            {"type": "p", "text": "设备验收合格后质量保证期为18个月。质保期内设备存在质量缺陷，我方负责免费修改和改正。"},
            {"type": "p", "text": "【待办-P1：决定是否延长质保期】"},
        ])
    else:
        blocks.extend([{"type": "p", "text": "致采购人：关于本项目，我公司郑重承诺如下。"},
                       {"type": "p", "text": "【具体承诺内容由经办编制】"}, {"type": "p", "text": "特此承诺。"}])
    blocks.extend([{"type": "p", "text": "响应人（盖单位章）：______"},
                   {"type": "p", "text": "法定代表人或授权代表（签字）：____ 日期：____年__月__日"}])
    docs["bid"].append(("promise", blocks))
    review = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")
    assert review["passed"] is has_draft
    assert [(f["rule"], f["severity"], f["key"]) for f in review["findings"]] == (
        [] if has_draft else [("empty_shell_mandatory_self_draft", "mandatory_submission", "promise")])


@pytest.mark.parametrize("clause", [
    "1. 质量保证承诺：我方负责免费修复设备缺陷并提交整改记录。",
    "1. 质量保证承诺:我方负责免费修复设备缺陷并提交整改记录。",
    "（1）质量保证承诺：我方负责免费修复设备缺陷并提交整改记录。",
    "（1）人员稳定保证：未经甲方书面许可，不擅自更换项目负责人。",
    "2. 违约责任承诺：按合同第九条承担相应违约责任。",
    "(1) 质量保证承诺（格式自拟，须签章）:我方负责免费修复设备缺陷并提交整改记录。",
])
def test_numbered_commitment_clause_remains_in_its_section(equipment_tender, clause):
    docs = _equipment_bid()
    docs["bid"].append(("promise", [
        {"type": "heading", "text": "10 售后服务承诺（格式自拟，须由授权代表签章）"},
        {"type": "p", "text": "1. 质量保证承诺：格式自拟。"},
        {"type": "p", "text": clause},
    ]))
    assert guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")["passed"]


@pytest.mark.parametrize("suffix", ["：", ":格式自拟", "：（格式自拟，如有）", ": 如有", "：见附件2"])
def test_commitment_colon_format_notes_leave_empty_shell_subject_to_check(equipment_tender, suffix):
    docs = _equipment_bid()
    docs["issues"].append(("p0", [
        {"type": "heading", "level": 1, "text": "P0 待办与风险"},
        {"type": "table", "header_rows": 1, "rows": [
            ["级别", "事项", "处理方式"],
            ["P0", "经办编制承诺内容", guardrail.TODO_CLEAR_NOTICE],
        ]},
    ]))
    docs["bid"].append(("promise", [
        {"type": "p", "text": "（1）履约承诺书" + suffix},
        {"type": "p", "text": "【待办-P0：经办编制承诺内容】"},
        {"type": "p", "text": "响应人（盖单位章）：______"},
    ]))
    finding, = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")["findings"]
    assert finding["rule"] == "empty_shell_mandatory_self_draft"


@pytest.mark.parametrize(("source_id", "expected"), [
    ("tender-2bb926bfdfe44c37a929fd363108ed30", "招标原件物理第 6 页"),
    ("tender-attachment-baa7de", "招标附件（tender-attachment-baa7de）物理第 6 页"),
])
def test_commitment_contradiction_identifies_main_pdf_and_attachment(source_id, expected):
    loaded = SimpleNamespace(
        pdf_row={"source_id": "tender-2bb926bfdfe44c37a929fd363108ed30"},
        tender_pages=lambda: [(source_id, 6, "质量保证期为18个月。")],
    )
    docs = {"bid": [("promise", [
        {"type": "heading", "text": "质量保证承诺书"},
        {"type": "p", "text": "质保期未在原件明确。"},
    ])]}
    findings = []
    guardrail._check_commitment_clauses(docs, loaded, findings)
    finding, = findings
    assert finding["rule"] == "checklist_vs_bid_clause_contradiction"
    assert expected in finding["issue"]
    assert "tender-2bb926bfdfe44c37a929fd363108ed30" not in finding["issue"]


@pytest.mark.parametrize(("response", "blocked"), [
    ("质保期等未在原件明确。", True),
    ("质保期故障响应时限未在原件明确。", False),
    ("质量保证期为18个月，额外延保期限未在合同明确。", False),
])
def test_commitment_denial_matches_the_specific_sourced_clause(equipment_tender, response, blocked):
    docs = _equipment_bid()
    docs["issues"][0][1].append({"type": "table", "rows": [
        ["事项", "依据"], ["质量保证期：验收合格后18个月", "合同物理第3页"],
    ]})
    docs["bid"].append(("warranty", [
        {"type": "heading", "text": "售后服务承诺"}, {"type": "p", "text": "（格式自拟）"},
        {"type": "p", "text": "设备成果出现质量缺陷时，我方负责免费修改和改正，按合同约定承担相关费用。"},
        {"type": "p", "text": response},
    ]))
    review = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")
    assert review["passed"] is not blocked
    if blocked:
        finding, = review["findings"]
        assert (finding["rule"], finding["severity"], finding["key"]) == (
            "checklist_vs_bid_clause_contradiction", "mandatory_submission", "warranty")
        assert "3" in finding["issue"] and "18个月" in finding["issue"].replace(" ", "")


def test_optional_declaration_fixed_form_and_technical_placeholder_remain_valid(semi_env, monkeypatch):
    monkeypatch.setattr(knowledge._knowledge(), "_page_texts", [
        "可持续服务承诺书（格式自拟，如适用）\n保密承诺函（按以下格式，固定全文不得修改）",
    ])
    docs = _equipment_bid()
    docs["bid"].append(("declarations", [
        {"type": "heading", "text": "可持续服务承诺书"}, {"type": "p", "text": "（格式自拟，如适用）"},
        {"type": "p", "text": "【待办-P3：经办确认适用性】"}, {"type": "heading", "text": "保密承诺函"},
        {"type": "p", "text": "我方依本合同保守所接触的技术资料及商业秘密。"},
    ]))
    assert guardrail.verify_semi_finished(None, docs, semi_env[2], "供应链服务")["passed"]


def test_checklist_only_clause_links_to_its_source_without_inventing_a_page(semi_env):
    docs = _equipment_bid()
    docs["issues"] = [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "table", "rows": [
        ["待核条款", "经办事项"], ["服务期限为三年", "与合同核对起算日期"],
    ]}])]
    docs["bid"].append(("response", [{"type": "heading", "text": "商务条款响应"},
                                      {"type": "p", "text": "服务期限未在原件规定。"}]))
    finding, = guardrail.verify_semi_finished(None, docs, semi_env[2], "数据运维")["findings"]
    assert finding["rule"] == "checklist_vs_bid_clause_contradiction"
    assert "待办" in finding["issue"] and "三年" in finding["issue"] and "物理第" not in finding["issue"]


def test_publish_returns_both_severities_and_clears_after_revision(equipment_tender, semi_env):
    docs = _equipment_bid()
    for role, chapters in docs.items():
        for order, (key, blocks) in enumerate(chapters, 1):
            if key != "technical_index":
                _dwrite(role, key, blocks, order)
    promise = [{"type": "heading", "text": "履约承诺书"}, {"type": "p", "text": "（格式自拟）"},
               {"type": "p", "text": "【具体内容待编】"}, {"type": "p", "text": "授权代表（签字）：______"}]
    _dwrite("bid", "promise", promise, 6)
    with pytest.raises(ValueError, match="核验未通过"):
        draft.call("draft_publish", {"project_title": "设备供货"})
    receipt, = (semi_env[2] / "claim-receipts").glob("*.json")
    details = json.loads(draft.call("draft_review_findings", {"review_id": receipt.stem})[0]["text"])
    assert {(f["rule"], f["severity"]) for f in details["findings"]} == {
        ("missing_evaluation_index_table", "review_navigation"),
        ("empty_shell_mandatory_self_draft", "mandatory_submission"),
    }
    _dwrite("bid", "technical_index", docs["bid"][2][1], 3)
    promise[2] = {"type": "p", "text": "本项目设备质保期间存在质量缺陷，我方按合同约定负责免费修改和改正。"}
    _dwrite("bid", "promise", promise, 6, expected_revision=1)
    published = json.loads(draft.call("draft_publish", {"project_title": "设备供货"})[0]["text"])
    assert published["version"] and (semi_env[2] / "releases" / published["version"] / "receipt.json").is_file()


def test_package_index_distinguishes_contract_stamp_from_acceptance_and_cross_links_pm(semi_env):
    summary = _kcall("bid_company_archive_summary")
    assert summary["performances"]["total"] == 2
    assert summary["performances"]["with_contract_stamp"] == 1  # G003 only; G004 only has acceptance!
    assert summary["performances"]["with_acceptance"] == 1
    assert summary["performances"]["with_invoice"] == 0
    assert "2 份业绩和 1 名人员" in summary["archive_scope_note"]
    assert "未命中的条件及所缺材料" in summary["archive_scope_note"]
    summary_tool = next(tool for tool in knowledge.tool_specs() if tool["name"] == "bid_company_archive_summary")
    assert all(term not in summary["archive_scope_note"] + summary_tool["description"] for term in ("示范库", "示范子集"))

    stamped = _kcall("bid_company_search_performances", require_contract_stamp=True)
    assert [(it["group_id"], it["match_tier"]) for it in stamped["items"]] == [
        ("G003", "confirmed"), ("G004", "needs_verification"),
    ]
    assert stamped["items"][1]["unverified_conditions"] == ["require_contract_stamp"]
    strict = _kcall("bid_company_search_performances", require_contract_stamp=True, filter_mode="strict")
    assert [it["group_id"] for it in strict["items"]] == ["G003"]
    assert "缺合同双方签章页" not in " ".join(stamped["items"][0]["known_gaps"])

    pot = _kcall("bid_company_search_performances", query="恒电位仪供货", min_year=2025)
    assert [it["group_id"] for it in pot["items"]] == ["G004"]
    assert any("合同双方签章页" in g for g in pot["items"][0]["known_gaps"])

    pers = _kcall("bid_company_search_personnel", min_cp_level="CP3", min_title="高级", only_pm_attested=True)
    assert [it["person_name"] for it in pers["items"]] == ["张三"]
    assert "G003" in pers["items"][0]["pm_performance_groups"]
    assert not pers["items"][0]["has_recent_social_security"]


def test_package_index_scales_to_1200_performances_and_50_personnel():
    groups = {}
    evidence = {}
    for i in range(1, 1201):
        gid = f"GP{i:04d}"
        eid1, eid2 = f"EP{i:04d}a", f"EP{i:04d}b"
        year = 2020 + (i % 6)
        amt = float(10 + (i % 200))
        is_target = (i == 987)
        title = "某燃气41路智能恒电位仪供货与调试项目" if is_target else f"常规管道防腐巡检维护项目第{i}标"
        scope = "30A/50V智能恒电位仪设备供货、安装及Modbus接入" if is_target else "日常防腐层检测与巡检服务"
        stamp_role = "合同签署页" if (i % 3 == 0 or is_target) else "验收报告"
        groups[gid] = {"group_id": gid, "category": "performance_contract", "title": title, "evidence_ids": [eid1, eid2]}
        evidence[eid1] = {
            "evidence_id": eid1, "group_id": gid, "title": title, "sha256": f"{i:064x}",
            "description": f"第1/2页：{title}－合同首页 | 合同金额（万元）：{amt} | 签订年份：{year} | 服务范围/专业：{scope}",
        }
        evidence[eid2] = {
            "evidence_id": eid2, "group_id": gid, "title": title, "sha256": f"{i + 5000:064x}",
            "description": f"第2/2页：{title}－{stamp_role}" + (" | 发票" if is_target else ""),
        }
    for j in range(1, 51):
        gid = f"GR{j:03d}"
        eid = f"ER{j:03d}"
        lvl = "CP3" if j == 37 else ("CP2" if j % 5 == 0 else "CP1")
        title_lvl = "高级" if j in (37, 12) else "中级"
        groups[gid] = {"group_id": gid, "category": "personnel_social_security", "title": f"员工{j} · 人员资质", "evidence_ids": [eid]}
        evidence[eid] = {
            "evidence_id": eid, "group_id": gid, "title": f"员工{j} · 人员资质", "sha256": f"{j + 9000:064x}",
            "description": f"第1/1页：员工{j} AMPP NACE {lvl} 证书 | 人员姓名：员工{j} | 资质/职称等级：{title_lvl}",
        }

    t0 = time.monotonic()
    idx = package_index.PackageIndex(groups, evidence)
    build_ms = (time.monotonic() - t0) * 1000
    assert idx.summary()["performances"]["total"] == 1200
    assert idx.summary()["personnel"]["total"] == 50
    assert "1200 份业绩和 50 名人员" in idx.summary()["archive_scope_note"]

    t1 = time.monotonic()
    res = idx.search_performances(query="恒电位仪 设备供货 Modbus", min_year=2023, min_amount_wan=50, require_contract_stamp=True, limit=10)
    query_ms = (time.monotonic() - t1) * 1000
    assert res["items"][0]["group_id"] == "GP0987"
    assert build_ms < 4000 and query_ms < 500

    pres = idx.search_personnel(min_cp_level="CP3", min_title="高级")
    assert [p["group_id"] for p in pres["items"]] == ["GR037"]


def test_guardrail_blocks_all_real_overreach_and_structural_defects(semi_env):
    # Intentionally inject every defect class found in Jiuquan/Jiangxi audits
    _dwrite("bid", "cover", [{"type": "title", "text": "某项目响应文件"}], order=1)
    # Missing TOC intentionally!
    _dwrite("bid", "score", [
        {"type": "heading", "level": 1, "text": "评分自评索引"},
        {"type": "table", "rows": [
            ["评分项", "满分", "自我评分", "页码"],
            ["企业业绩", "6", "6（满分）", "[[page:perf]]"],
            ["人员资质", "7", "3", "[[page:missing_anchor]]"],
        ]},
        {"type": "table", "rows": [
            ["评审因素", "状态"],
            ["2023年以来同类业绩", "满足"],
            ["营业执照", "已核（E001）"],
        ]},
    ], order=2)
    _dwrite("bid", "perf", [
        {"type": "heading", "level": 1, "text": "企业业绩"},
        {"type": "p", "text": "现有10项已足以满足企业业绩满分所需数量；按增量口径稳妥可得 6 分。拟以制造商身份响应。"},
        {"type": "p", "text": "我们保证并承诺在合同签订之日起8周（首批）内到货，余批按年度计划通知后8周内交付，两项同时满足。"},
        {"type": "table", "rows": [
            ["序号", "类似业绩项目名称", "业主"],
            ["1", "甲管道阴保检测项目", "甲能源"],
            ["2", "乙恒电位仪采购安装项目", "乙燃气"],
        ]},
        {"type": "p", "text": "序号1："},
        {"type": "table", "rows": [["项目名称", "甲管道阴保检测项目"]]},
        {"type": "p", "text": "序号2："},
        {"type": "table", "rows": [["项目名称", "丙完全不相关的项目"]]},
        {"type": "group", "group_id": "G004", "caption": "业绩原件"},
        {"type": "group", "group_id": "G002", "caption": "审计原件"},
        {"type": "group", "group_id": "G005", "caption": "人员原件"},
    ], order=3)
    _dwrite("issues", "todo", [
        {"type": "heading", "level": 1, "text": "待办与风险清单"},
        {"type": "p", "text": guardrail.TODO_CLEAR_NOTICE},
        {"type": "p", "text": "请确认最终报价。"},
    ], order=1)

    with pytest.raises(ValueError, match="核验未通过") as exc:
        draft.call("draft_publish", {"project_title": "测试项目"})
    # Read full saved guardrail receipt
    receipt_files = list((semi_env[2] / "claim-receipts").glob("*.json"))
    assert len(receipt_files) == 1
    saved = json.loads(receipt_files[0].read_bytes())["review"]
    assert saved["costs"]["new_requests"] == 0
    rules = {f["rule"] for f in saved["findings"]}
    assert "toc_required" in rules
    assert "dangling_pageref" in rules
    assert "performance_sequence_mismatch" in rules
    assert "overreach_score" in rules
    assert "overreach_self_score_cell" in rules
    assert "overreach_qual_status_cell" in rules
    assert "unapproved_identity" in rules
    assert "unilateral_conflict_resolution" in rules
    assert "unapproved_delivery_commitment" in rules
    assert "missing_gap_in_checklist" in rules


def test_clean_semi_finished_bid_publishes_two_docs_with_zero_false_positives(semi_env):
    _dwrite("bid", "cover", [
        {"type": "title", "text": "测试采购项目响应文件", "align": "center"},
        {"type": "p", "text": "响应人名称（盖章）：示例科技有限公司", "align": "center"},
        {"type": "p", "text": "日期：2026 年   月   日", "align": "center"},
    ], order=1)
    _dwrite("bid", "toc", [
        {"type": "heading", "level": 1, "text": "目录", "page_break_before": True},
        {"type": "toc"},
    ], order=2)
    _dwrite("bid", "index", [
        {"type": "heading", "level": 1, "text": "评审导航与自检", "page_break_before": True},
        {"type": "p", "text": "招标评分规则原文：在满足1项资格要求基础上，每多提供1项得2分，满分6分；本公司当前不预估得分，由经办人核验后核算。"},
        {"type": "table", "rows": [
            ["评分项", "满分", "自我评分", "页码"],
            ["企业业绩", "6", "【待办-P1：经办核算】", "[[link:perf|企业业绩]] [[page:perf]]"],
            ["技术方案（本阶段留空）", "30", "待编", "[[link:tech|技术方案]] [[page:tech]]"],
        ]},
        {"type": "table", "rows": [
            ["评审因素", "状态"],
            ["境内注册营业执照（统一社会信用代码91000000000000000X）", "满足"],
            ["同类业绩要求", "候选在册，G004缺合同签章页及发票，暂不足以认定资格满足"],
        ]},
    ], order=3)
    _dwrite("bid", "perf", [
        {"type": "heading", "level": 1, "text": "企业业绩候选"},
        {"type": "p", "text": "交货期存在原文口径张力（8周与3年分批），能否同时满足须以采购人澄清为准，本稿填位留待【待办-P3：澄清后经办填写】。"},
        {"type": "table", "rows": [
            ["序号", "类似业绩项目名称", "业主"],
            ["1", "甲管道阴保检测项目", "甲能源"],
            ["2", "乙恒电位仪采购安装项目", "乙燃气"],
        ]},
        {"type": "p", "text": "序号1："},
        {"type": "table", "rows": [["项目名称", "甲管道阴保检测项目"]]},
        {"type": "p", "text": "序号2："},
        {"type": "table", "rows": [["项目名称", "乙恒电位仪采购安装项目"]]},
        {"type": "group", "group_id": "G003", "caption": "业绩1原件"},
        {"type": "group", "group_id": "G004", "caption": "业绩2原件"},
        {"type": "group", "group_id": "G002", "caption": "财务审计原件"},
        {"type": "group", "group_id": "G005", "caption": "人员原件"},
    ], order=4)
    _dwrite("bid", "tech", [
        {"type": "heading", "level": 1, "text": "技术方案（本阶段暂缓）"},
        {"type": "p", "text": "技术方案正文暂由技术团队另行编制，本稿保留目录占位。"},
    ], order=5)
    _dwrite("issues", "todo", [
        {"type": "heading", "level": 1, "text": "待办与风险清单"},
        {"type": "p", "text": guardrail.TODO_CLEAR_NOTICE},
        {"type": "table", "rows": [
            ["优先级", "事项", "说明"],
            ["P0", "补齐业绩合同签章页与发票", "G004缺合同签署页与发票，待经办补齐"],
            ["P0", "人员社保与劳动合同", "张三缺近6个月社保与劳动合同，且人选待经办确认"],
            ["P0", "审计附注与审计机构执业证书", "G002未见财务报表附注及审计机构证照，须核补"],
            ["P3", "交货期澄清（8周 vs 3年）", "原件两处口径冲突，须发问询澄清后再填响应函"],
        ]},
    ], order=1)

    receipt = json.loads(draft.call("draft_publish", {"project_title": "测试项目"})[0]["text"])
    assert receipt["binding"]["schema"] == "bid.semi-finished-release.v1"
    assert set(receipt["files"]) == {"投标文件.docx", "待办与风险清单.docx"}

    rel_dir = semi_env[2] / "releases" / receipt["version"]
    bid_doc = Document(rel_dir / "投标文件.docx")
    instr = " ".join(bid_doc.element.xpath("//w:instrText/text()"))
    assert 'TOC \\o "1-3"' in instr
    assert "PAGEREF perf" in instr
    assert "perf" in [b.get(qn("w:name")) for b in bid_doc.element.xpath("//w:bookmarkStart")]
    assert preview._role_filename(receipt, "bid") == "投标文件.docx"
    assert preview._role_filename(receipt, "issues") == "待办与风险清单.docx"


def test_guardrail_first_batch_delivery_order_and_tender_exemption():
    docs = {
        "bid": [
            ("cover", [{"type": "title", "text": "测试"}]),
            ("toc", [{"type": "toc"}]),
            ("letter", [
                {"type": "p", "text": "我们保证并承诺在合同签订之日起 8 周（首批）完成交付。"},
                {"type": "p", "text": "技术部分 40 分中人员资质约 7 分可由现有材料支撑。"},
                {"type": "table", "rows": [
                    ["序号", "交付期"],
                    ["1", "合同签订之日起 8 周（首批 21 路）；后续按年度计划分批交付"],
                ]},
            ]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "待办事项"}])],
    }
    findings_no_tender = []
    guardrail._check_overreach(docs, tender_compact="交货期限3年交付时间8周", auth_compact="", findings=findings_no_tender)
    delivery_locs = [f["location"] for f in findings_no_tender if f["rule"] == "unapproved_delivery_commitment"]
    score_locs = [f["location"] for f in findings_no_tender if f["rule"] == "overreach_score"]
    assert "block:1" in delivery_locs
    assert "block:3:row:2:col:2" in delivery_locs
    assert "block:2" in score_locs

    # If the frozen tender itself genuinely defines "首批", the guardrail must NOT false-positive.
    findings_with_tender = []
    guardrail._check_overreach(docs, tender_compact="首批21路合同签订之日起8周内交付", auth_compact="", findings=findings_with_tender)
    assert not any(f["rule"] == "unapproved_delivery_commitment" for f in findings_with_tender)


@pytest.mark.parametrize("command", [
    "AUTOTEXT", "DOCPROPERTY", "MERGEFIELD", "MACROBUTTON", "INCLUDETEXT", "REF",
    "PAGE", "NUMPAGES", "PAGEREF REF", 'TOC \\o "1-3"',
])
def test_issued_form_checks_simple_and_split_nested_field_codes(monkeypatch, command):
    for simple in (True, False):
        original = Document()
        paragraph = original.add_paragraph()
        if simple:
            field = OxmlElement("w:fldSimple")
            field.set(qn("w:instr"), command)
            paragraph._p.append(field)
        else:
            # Wrap a split field inside an otherwise allowed complex field.
            for kind, value in [
                ("fldChar", "begin"), ("instrText", " TOC "), ("fldChar", "begin"),
                ("instrText", command[:2]), ("instrText", command[2:]), ("fldChar", "separate"),
                ("fldChar", "end"), ("fldChar", "end"),
            ]:
                element = OxmlElement("w:" + kind)
                if kind == "fldChar":
                    element.set(qn("w:fldCharType"), value)
                else:
                    element.text = value
                paragraph.add_run()._r.append(element)
        buf = io.BytesIO()
        original.save(buf)
        monkeypatch.setattr(knowledge, "tender_docx_bytes", lambda source: buf.getvalue())
        target = Document()
        block = {"type": "issued_form", "source_id": "fixture"}
        draft._block(target, block, draft.DocumentStyle())
        # Unsupported simple fields and fields nested in executable
        # instruction regions are both flattened.
        expected = [command] if simple and command.split()[0] in {"PAGE", "NUMPAGES", "PAGEREF", "TOC"} else []
        assert list(draft._field_instructions(target.element.body)) == expected


@pytest.mark.parametrize("form_type,first_row,header_override,repeated", [
    ("table", ["联系人", ""], None, False),
    ("table", ["项目", "说明"], None, True),
    ("table", ["字段", "值"], 0, False),
    ("table", ["联系人", ""], 1, True),
    ("source_table", ["响应人名称", "", "单位地址", ""], None, False),
    ("source_table", ["序号", "项目名称", "单位"], None, True),
    ("source_table", ["姓名", "", "职务", ""], 1, True),
])
def test_table_repeat_header_uses_original_form_and_explicit_override(
        monkeypatch, form_type, first_row, header_override, repeated):
    rows = [first_row, [""] * len(first_row)]
    block = {"type": form_type}
    if form_type == "source_table":
        monkeypatch.setattr(knowledge, "tender_table", lambda page, table: {"rows": rows})
        block.update(page=1, table=1, fills=[[1, 0, "改填值"]])
    else:
        block["rows"] = rows
    if header_override is not None:
        block["header_rows"] = header_override
    doc = Document()
    draft._table(doc, block, draft.DocumentStyle())
    assert bool(doc.tables[0].rows[0]._tr.xpath("./w:trPr/w:tblHeader")) == repeated


@pytest.mark.parametrize("key,with_field", [("contents", True), ("toc", False)])
def test_directory_heading_has_bookmark_and_page_break_outside_outline(tmp_path, key, with_field):
    blocks = [{"type": "heading", "text": "目　录", "anchor": "contents_title", "page_break_before": True}]
    if with_field:
        blocks.append({"type": "toc"})
    output = tmp_path / "outline.docx"
    draft._render("bid", [(key, blocks), ("chapter", [{"type": "heading", "text": "正文"}])], output, "测试")
    paragraphs = Document(output).paragraphs
    title = next(p for p in paragraphs if p.text == "目　录")
    assert title.style.name == "Normal" and title.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert title.paragraph_format.space_after.pt == 8 and title.paragraph_format.page_break_before
    assert all(run.bold for run in title.runs if run.text)
    assert set(title._p.xpath(".//w:bookmarkStart/@w:name")) == {key, "contents_title"}
    assert next(p for p in paragraphs if p.text == "正文").style.name == "Heading 1"


@pytest.mark.parametrize("boundary", ["implicit", "explicit_break", "explicit_flag", "cover_ends_with_break"])
def test_cover_has_exactly_one_page_boundary_before_contents(tmp_path, boundary):
    cover = [{"type": "title", "text": "投标文件"}, {"type": "p", "text": "响应人：待填写"}]
    heading = {"type": "heading", "text": "目录"}
    contents = [heading, {"type": "toc"}]
    if boundary == "explicit_break":
        contents.insert(0, {"type": "break"})
    elif boundary == "explicit_flag":
        heading["page_break_before"] = True
    elif boundary == "cover_ends_with_break":
        cover.append({"type": "break"})
    target = tmp_path / "cover-page.docx"
    draft._render("bid", [("cover", cover), ("toc", contents)], target, "测试")
    paragraphs = Document(target).paragraphs
    last_cover = next(i for i, p in enumerate(paragraphs) if p.text == "响应人：待填写")
    contents_title = next(i for i, p in enumerate(paragraphs) if p.text == "目录")
    boundaries = sum(len(p._p.xpath(".//w:br[@w:type='page']")) for p in paragraphs)
    boundaries += sum(p.paragraph_format.page_break_before is True for p in paragraphs)
    assert boundaries == 1
    if boundary == "explicit_flag":
        assert paragraphs[contents_title].paragraph_format.page_break_before is True
    else:
        assert len(paragraphs[last_cover + 1:contents_title]) == 1
        assert paragraphs[last_cover + 1]._p.xpath(".//w:br[@w:type='page']")


@pytest.mark.parametrize("boundary", ["implicit", "explicit_break", "explicit_flag", "toc_ends_with_break", "same_chapter"])
def test_toc_has_exactly_one_page_boundary_before_review_or_body(tmp_path, boundary):
    contents = [{"type": "title", "text": "目　录"}, {"type": "toc"}]
    review_heading = {"type": "heading", "text": "评审索引表"}
    review = [review_heading, {"type": "p", "text": "按招标文件评审条款建立索引。"}]
    if boundary == "explicit_break":
        review.insert(0, {"type": "break"})
    elif boundary == "explicit_flag":
        review_heading["page_break_before"] = True
    elif boundary == "toc_ends_with_break":
        contents.append({"type": "break"})
    chapters = [("toc", contents + review)] if boundary == "same_chapter" else [("toc", contents), ("review_index", review)]
    target = tmp_path / "toc-boundary.docx"
    draft._render("bid", chapters, target, "测试")
    paragraphs = Document(target).paragraphs
    review_idx = next(i for i, p in enumerate(paragraphs) if p.text == "评审索引表")
    boundaries = sum(len(p._p.xpath(".//w:br[@w:type='page']")) for p in paragraphs)
    boundaries += sum(p.paragraph_format.page_break_before is True for p in paragraphs)
    assert boundaries == 1
    if boundary in {"implicit", "explicit_flag", "same_chapter"}:
        assert paragraphs[review_idx].paragraph_format.page_break_before is True
    else:
        assert paragraphs[review_idx - 1]._p.xpath(".//w:br[@w:type='page']")


@pytest.mark.parametrize("text,statement,blocked", [
    ("日期：2031 年 5 月", "", True),
    ("2031年5月8日", "", True),
    ("日期：2031 年 5 月 8 日", "本项目开标日期为2031年5月8日", True),
    ("日期：2031 年 5 月 8 日", "本次递交日期为2031年5月8日", False),
    ("日期：2031 年 5 月 9 日", "本次递交日期为2031年5月8日", True),
    ("日期：2031 年   月   日", "", False),
    ("日期：____年__月__日", "", False),
    ("日期：【待填】", "", False),
    ("2031 年 5 月设备采购项目响应文件", "", False),
])
def test_cover_date_requires_matching_project_decision(semi_env, monkeypatch, text, statement, blocked):
    decisions = [{"statement": statement}] if statement else []
    monkeypatch.setattr(knowledge._knowledge(), "authorizations", decisions)
    docs = {"bid": [("cover", [{"type": "p", "text": text}]),
                    ("toc", [{"type": "toc"}]),
                    ("chapter", [{"type": "p", "text": "日期：2031年6月1日"}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "待核"}])]}
    findings = guardrail.verify_semi_finished(None, docs, semi_env[2], "测试")["findings"]
    dates = [item for item in findings if item["rule"] == "cover_date_filled"]
    assert len(dates) == int(blocked)
    assert all(item["key"] == "cover" for item in dates)


def test_submission_receipts_and_cover_or_field_notes_require_action(semi_env, monkeypatch):
    loaded = knowledge._knowledge()
    monkeypatch.setattr(loaded, "authorizations", [{"statement": "本项目招标文件下载已完成。另请办理 CA 数字证书。"}])
    docs = {"bid": [
        ("cover", [{"type": "p", "text": "【待办-P2：经办核签日期】____年__月__日"},
                   {"type": "p", "text": "经办提示：封标前核对报价"},
                   {"type": "p", "text": "____年__月__日"}]),
        ("toc", [{"type": "toc"}, {"type": "p", "text": "发文后右键“更新域—更新整个目录”即可刷新页码。"}]),
        ("submit", [{"type": "p", "text": "我方已于2026年12月1日至5日期间获取招标文件并办理CA证书电子钥匙。"},
                    {"type": "p", "text": "CA 已激活，已完成平台报名，已经缴纳标书费。"},
                    {"type": "p", "text": "请确认是否已下载招标文件。尚未激活CA，按采购文件规定办理。"},
                    {"type": "p", "text": "【待办-P0：确认已完成平台报名】"},
                    {"type": "p", "text": "按 F9 更新页码。"}]),
    ], "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]}
    findings = guardrail.verify_semi_finished(None, docs, semi_env[2], "测试")["findings"]
    assert {(f["location"], f["step"]) for f in findings if f["rule"] == "unverified_submission_completion"} == {
        ("block:1", "ca_issue"), ("block:2", "ca_activation"), ("block:2", "platform_signup"), ("block:2", "tender_fee"),
    }
    assert [f["location"] for f in findings if f["rule"] == "cover_handling_note"] == ["block:1", "block:2"]
    assert [f["key"] for f in findings if f["rule"] == "stale_field_refresh_note"] == ["toc", "submit"]


def test_verified_company_fact_must_bind_the_specific_submission_original(semi_env, monkeypatch):
    loaded = knowledge._knowledge()
    original = loaded.evidence["E001"]
    fact = {"label": "CA数字证书办理", "value": "已完成", "status": "verified_company_original",
            "evidence_id": "E001", "source_refs": [original["source_id"]], "source_sha256": original["sha256"]}
    monkeypatch.setattr(loaded, "facts", [fact])
    assert guardrail._supported_submission_steps(loaded, []) == {"ca_issue"}
    fact["source_sha256"] = "1" * 64
    assert guardrail._supported_submission_steps(loaded, []) == set()


@pytest.mark.parametrize("statement", [
    "本公司信用良好。", "我方未被列入严重违法失信名单。", "投标人未被列入经营异常名录。",
    "本企业无重大行政处罚或不良行为记录。",
])
def test_current_credit_assertions_require_corresponding_current_proof(semi_env, monkeypatch, statement):
    tmp_path, _, _ = semi_env
    loaded = knowledge._knowledge()
    docs = {"bid": [("toc", [{"type": "toc"}]), ("company", [{"type": "p", "text": statement}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]}

    def review():
        return guardrail.verify_semi_finished(None, docs, tmp_path, "示例")

    assert any(f["rule"] == "unverified_current_credit" for f in review()["findings"])
    monkeypatch.setattr(loaded, "authorizations", [{"statement": "已核验历史信用查询报告。" + statement}])
    assert not review()["passed"]
    loaded.authorizations[:] = [{"statement": "本次已核验信用查询报告。" + statement}]
    assert review()["passed"]
    loaded.authorizations.clear()
    docs["bid"][1][1][0]["text"] = "经办需核实本公司是否未被列入严重违法失信名单。"
    assert review()["passed"]


def test_literal_credit_declaration_can_retain_original_clause_with_signing_slot_and_todo(semi_env):
    tmp_path, manifest, _ = semi_env
    title = "企业信用声明函"
    claim = "本公司信用良好，未被列入经营异常名录。"
    stamp = "投标人（签章）：________"
    todo = "【待办-P2：凭当期信用查询凭证核签声明函】"
    original = Document()
    original.add_paragraph(title)
    original.add_paragraph(claim)
    original.add_paragraph(stamp)
    path = tmp_path / "声明函.docx"
    original.save(path)
    manifest["docx"] = [{"source_id": "credit-form", "path": str(path), "title": path.name,
                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]
    bound = tmp_path / "manifest.json"
    bound.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    blocks = [{"type": "heading", "text": title}, {"type": "p", "text": claim},
              {"type": "p", "text": stamp}, {"type": "p", "text": todo}]
    docs = {"bid": [("toc", [{"type": "toc"}]), ("declaration", blocks)],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": todo}])]}

    def review():
        return guardrail.verify_semi_finished(bound, docs, tmp_path, "示例")

    assert review()["passed"]
    blocks[0]["text"] = "信用情况综述"
    assert any(f["rule"] == "unverified_current_credit" for f in review()["findings"])
    blocks[0]["text"] = title
    blocks.pop(2)
    assert any(f["rule"] == "unverified_current_credit" for f in review()["findings"])
    blocks[:] = [{"type": "issued_form", "source_id": "credit-form", "caption": todo}]
    assert review()["passed"]
    blocks[0].pop("caption")
    assert any(f["rule"] == "unverified_credit_form_pending" for f in review()["findings"])


@pytest.mark.parametrize("tag", ["【待办-P3】", "【待办-P3：】", "【待办-P3：　】", "【待核】"])
def test_checklist_rejects_unhighlighted_markers_but_allows_clearance_literal(semi_env, tag):
    tmp_path, _, _ = semi_env
    p = {"type": "p", "text": f"{guardrail.TODO_CLEAR_NOTICE}。{tag}"}
    docs = {"bid": [("toc", [{"type": "toc"}])], "issues": [("todo", [p])]}
    findings = guardrail.verify_semi_finished(None, docs, tmp_path, "示例")["findings"]
    assert [(f["doc"], f["matched"]) for f in findings if f["rule"] == "nonstandard_todo_marker"] == [("issues", tag)]
    p["text"] = f"{guardrail.TODO_CLEAR_NOTICE}。【待办-P3：核对采购澄清回复】"
    assert guardrail.verify_semi_finished(None, docs, tmp_path, "示例")["passed"]
    long_body = "核对招标文件第18页报价表及工程量清单暂估价条款并补充经办签章确认原件" * 6
    assert 200 < len(long_body) < 400
    p["text"] = f"{guardrail.TODO_CLEAR_NOTICE}。【待办-P0：{long_body}】"
    assert guardrail.verify_semi_finished(None, docs, tmp_path, "示例")["passed"]


def test_preliminary_evaluation_items_require_dual_links_in_the_last_cell(semi_env):
    tmp_path, manifest, _ = semi_env
    original = Document()
    original.add_paragraph("初步评审标准表")
    names = ["单位名称", "签字盖章", "报价唯一", "许可证", "履约响应"]
    groups = ["形式评审标准", "", "", "资格评审标准", "响应性评审标准"]
    table = original.add_table(rows=0, cols=4)
    for values in [("序号", "评审内容", "", "评审标准"),
                   *[(str(i), group, name, "按原件核对") for i, (group, name) in enumerate(zip(groups, names), 1)]]:
        for cell, value in zip(table.add_row().cells, values, strict=True):
            cell.text = value
    table.cell(0, 1).merge(table.cell(0, 2))
    path = tmp_path / "review.docx"
    original.save(path)
    manifest["docx"] = [{"source_id": "review-source", "path": str(path), "title": path.name,
                         "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]
    bound = tmp_path / "manifest.json"
    bound.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    rows = [["评审项目", "评审标准", "本稿对应位置与页码"], *[[name, "按原件核对", "第 8 页"] for name in names]]
    docs = {"bid": [("toc", [{"type": "toc"}, {"type": "heading", "text": "初步评审表／废标一览表"},
                             {"type": "table", "rows": rows}]),
                    ("proof", [{"type": "heading", "text": "资格证明", "anchor": "evidence_here"}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]}

    def review():
        return guardrail.verify_semi_finished(bound, docs, tmp_path, "示例")

    assert list(guardrail._evaluation_sources(knowledge._knowledge(bound))["初步评审"]["items"].values()) == names
    assert [f["matched"] for f in review()["findings"] if f["rule"] == "review_navigation"] == names
    for row in rows[1:]:
        row[-1] = "[[link:evidence_here|证明材料]]（[[page:evidence_here]]）"
    assert review()["passed"]
    rows[1][-1] = "[[link:evidence_here|证明材料]]"
    assert any(f.get("reason") == "missing_navigation_fields" and f["matched"] == names[0] for f in review()["findings"])
    rows.pop(1)
    assert any(f["rule"] == "missing_evaluation_index_table" and f["missing_items"] == names[:1] for f in review()["findings"])


def test_bare_template_keys_in_main_text_and_embedded_word(semi_env):
    word = Document()
    paragraph = word.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
    paragraph.add_run("in")
    paragraph.add_run("put6")
    original = io.BytesIO()
    word.save(original)
    loaded = SimpleNamespace(tender_docx_bytes=lambda _: original.getvalue())
    docs = {"bid": [("form", [{"type": "table", "rows": [["待补", "input3"]]},
                             {"type": "p", "text": "[[link:input5|正文引用]] [[page:input5]]"},
                             {"type": "issued_form", "source_id": "manual"}])],
            "issues": [("todo", [{"type": "p", "text": "清除模板键 input1"}])]}
    findings = []
    guardrail._check_template_keys(docs, loaded, findings)
    assert [(f["location"], f["matched"]) for f in findings] == [
        ("block:1:row:1:col:2", "input3"), ("block:3:form:paragraph:1", "input6"),
    ]


def test_wps_field_errors_keep_physical_pages_and_limit_summary(tmp_path, monkeypatch):
    fragments = ["错误！未定义", "错误！ 未找到引用源", "Error! Reference source not found",
                 "Error! Bookmark\nnot defined", "Error! Not a valid bookmark", "[[page:target]]"]
    pages = [SimpleNamespace(extract_text=lambda value=value: value) for value in ["正常页", *fragments]]
    errors = preview._scan_field_errors(pages)
    assert [error["page"] for error in errors] == list(range(2, 8))
    assert all(error["snippet"] for error in errors)
    assert preview._scan_field_errors(pages[:1]) == []
    monkeypatch.setenv("DSH_BID_OUTPUT", str(tmp_path))
    monkeypatch.setattr(preview, "ensure", lambda *args: tmp_path)
    receipt = {"pageCount": len(pages), "pdf_sha256": "fixture", "field_errors": errors}
    (tmp_path / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    summary = json.loads(preview.call("draft_preview", {"doc": "bid", "version": "fixture", "view": "summary"})[0]["text"])
    assert summary["field_errors_count"] == len(errors)
    assert summary["field_errors"] == errors[:5]


def _visible_typeface(paragraph):
    run = next(run for run in paragraph.runs if run.text)
    size = run._r.xpath("./w:rPr/w:sz/@w:val") or paragraph.style.element.xpath("./w:rPr/w:sz/@w:val")
    east_asia = (
        run._r.xpath("./w:rPr/w:rFonts/@w:eastAsia")
        or paragraph.style.element.xpath("./w:rPr/w:rFonts/@w:eastAsia")
    )
    return int(size[0]) / 2, east_asia[0]


def _assert_unindented(paragraph):
    assert paragraph.paragraph_format.first_line_indent == 0
    assert paragraph._p.xpath("./w:pPr/w:ind/@w:firstLine") == ["0"]
    assert paragraph._p.xpath("./w:pPr/w:ind/@w:firstLineChars") == ["0"]


@pytest.mark.parametrize("main_kind,main_title", [
    ("title", "投 标 文 件"),
    ("p", "响应文件"),
    ("p", "投标文件（商务部分）"),
])
def test_cover_typography_preserves_company_default_body(semi_env, main_kind, main_title):
    project = "城市公共设施维护及应急保障服务采购项目"
    meta = "投标人：示例科技有限公司"
    note = "说明：本文件为商务半成品，报价与签章仍需经办人核对后补齐。"
    cover = [
        {"type": "title", "text": project},
        {"type": main_kind, "text": main_title},
        {"type": "p", "text": meta},
        {"type": "p", "text": note},
    ]
    body = [{"type": "heading", "text": f"正文标题{level}", "level": level} for level in (1, 2, 3)]
    body.append({"type": "p", "text": "左对齐的普通正文。", "align": "left"})
    output = semi_env[0] / "cover-layout.docx"
    draft._render("bid", [("cover", cover), ("business", body)], output, project)
    doc = Document(output)
    paragraphs = {p.text: p for p in doc.paragraphs}

    for text, size in [(project, 22), (main_title, 46)]:
        paragraph = paragraphs[text]
        assert _visible_typeface(paragraph) == (size, "宋体")
        assert paragraph.alignment == WD_ALIGN_PARAGRAPH.CENTER
        for run in paragraph.runs:
            if run.text:
                assert run.bold if run.bold is not None else paragraph.style.font.bold
    assert paragraphs[project].paragraph_format.line_spacing == pytest.approx(1.3)
    assert 54 <= paragraphs[project].paragraph_format.space_before.pt <= 72
    metadata_size, metadata_font = _visible_typeface(paragraphs[meta])
    assert metadata_size == 16
    assert metadata_font == "宋体"
    assert paragraphs[meta].alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert paragraphs[meta].paragraph_format.line_spacing == pytest.approx(1.5)
    assert paragraphs[meta].paragraph_format.space_before.pt > 100
    assert _visible_typeface(paragraphs[note]) == (12, "宋体")
    for block in cover:
        _assert_unindented(paragraphs[block["text"]])

    for level, size in enumerate((16, 15, 14), start=1):
        assert _visible_typeface(paragraphs[f"正文标题{level}"]) == (size, "宋体")
    plain = paragraphs["左对齐的普通正文。"]
    assert _visible_typeface(plain) == (12, "宋体")
    assert not plain._p.xpath("./w:pPr/w:ind/@w:firstLine | ./w:pPr/w:ind/@w:firstLineChars")
    assert plain.style.element.xpath("./w:pPr/w:ind/@w:firstLineChars") == ["200"]
    assert plain.style.paragraph_format.line_spacing == pytest.approx(1.5)


def test_center_right_toc_and_image_paragraphs_clear_first_line_indent(semi_env):
    chapters = [
        ("contents", [{"type": "heading", "text": "目录"}, {"type": "toc"},
                      {"type": "p", "text": "目录使用说明。"}]),
        ("body", [{"type": "p", "text": "业务居中行", "align": "center"},
                  {"type": "p", "text": "业务落款行", "align": "right"},
                  {"type": "evidence", "evidence_id": "E003", "caption": "业绩原件图注"}]),
    ]
    output = semi_env[0] / "paragraph-layout.docx"
    draft._render("bid", chapters, output, "测试")
    paragraphs = Document(output).paragraphs
    by_text = {p.text: p for p in paragraphs}
    for text in ("目录", "目录使用说明。", "业务居中行", "业务落款行", "业绩原件图注"):
        _assert_unindented(by_text[text])
    assert by_text["业务居中行"].alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert by_text["业务落款行"].alignment == WD_ALIGN_PARAGRAPH.RIGHT
    assert by_text["业绩原件图注"].alignment == WD_ALIGN_PARAGRAPH.CENTER
    picture = next(p for p in paragraphs if p._p.xpath(".//w:drawing"))
    _assert_unindented(picture)
    toc = next(p for p in paragraphs if p._p.xpath(".//w:instrText[contains(., 'TOC')]"))
    _assert_unindented(toc)


def _table_fixture(columns):
    headings = ["序号"] + [f"字段{n}" for n in range(2, columns + 1)]
    values = ["1"] + ["待录"] * (columns - 1)
    return [headings, values]


def test_wide_portrait_table_has_smaller_song_type_and_cell_padding(tmp_path):
    target = tmp_path / "portrait-tables.docx"
    tables = [{"type": "table", "rows": _table_fixture(n)} for n in (6, 7)]
    draft._render("bid", [("schedule", tables)], target, "测试")
    doc = Document(target)
    assert len(doc.sections) == 1
    assert doc.sections[0].orientation == WD_ORIENT.PORTRAIT
    narrow, wide = doc.tables
    for table, size in [(narrow, 10.5), (wide, 9)]:
        assert _visible_typeface(table.cell(0, 0).paragraphs[0]) == (size, "宋体")
        assert _visible_typeface(table.cell(1, 1).paragraphs[0]) == (size, "宋体")
    for edge in ("top", "bottom", "left", "right"):
        path = f"./w:tblPr/w:tblCellMar/w:{edge}/@w:w"
        assert int(wide._tbl.xpath(path)[0]) < int(narrow._tbl.xpath(path)[0])


@pytest.mark.parametrize("kind", ["table", "source_table"])
def test_landscape_table_is_between_a4_sections_with_continued_page_numbers(tmp_path, monkeypatch, kind):
    rows = _table_fixture(8)
    block = {"type": kind, "landscape": True}
    if kind == "table":
        block["rows"] = rows
    else:
        source_rows = [list(row) for row in rows]
        source_rows[1][1] = ""
        monkeypatch.setattr(knowledge, "tender_table", lambda page, table: {"rows": source_rows})
        block.update(page=1, table=1, fills=[[1, 1, "已核填入"]])
    draft._check_block(block)
    with pytest.raises(ValueError, match="landscape"):
        draft._check_block({**block, "landscape": "true"})
    assert "landscape" in draft.GRAMMAR

    target = tmp_path / "a4-sections.docx"
    blocks = [{"type": "p", "text": "表前正文"}, block, {"type": "p", "text": "表后正文", "page_break_before": True}]
    draft._render("bid", [("schedule", blocks)], target, "测试")
    doc = Document(target)
    assert [sec.orientation for sec in doc.sections] == [
        WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT,
    ]
    for section, (width, height) in zip(doc.sections, [(21, 29.7), (29.7, 21), (21, 29.7)], strict=True):
        assert section.page_width.cm == pytest.approx(width, abs=0.03)
        assert section.page_height.cm == pytest.approx(height, abs=0.03)
        commands = section.footer._element.xpath(".//w:instrText/text() | .//w:fldSimple/@w:instr")
        assert any(command.strip().split()[0] == "PAGE" for command in commands if command.strip())
    assert doc.sections[0]._sectPr.xpath("./w:pgNumType/@w:start") == ["1"]
    assert all(not sec._sectPr.xpath("./w:pgNumType/@w:start") for sec in doc.sections[1:])
    body = list(doc.element.body)
    breaks = [i for i, child in enumerate(body) if child.xpath("./w:pPr/w:sectPr")]
    table = doc.tables[0]
    assert breaks[0] < body.index(table._tbl) < breaks[1]
    assert _visible_typeface(table.cell(0, 0).paragraphs[0]) == (9, "宋体")
    assert table.cell(1, 1).text == ("已核填入" if kind == "source_table" else "待录")


def test_consecutive_landscape_tables_at_document_edges_have_no_empty_portrait_sections(tmp_path):
    table = {"type": "table", "rows": _table_fixture(8), "landscape": True}
    output = tmp_path / "adjacent-landscape.docx"
    draft._render("bid", [("schedules", [table, table])], output, "测试")
    doc = Document(output)
    assert len(doc.tables) == 2
    assert [section.orientation for section in doc.sections] == [WD_ORIENT.LANDSCAPE]
    assert doc.sections[0]._sectPr.xpath("./w:pgNumType/@w:start") == ["1"]


@pytest.mark.parametrize("order", [(9, 11), (11, 9)])
def test_attachment_order_uses_group_caption_and_adjacent_evidence_heading(semi_env, order):
    one, two = order
    docs = {
        "bid": [
            ("toc", [{"type": "toc"}]),
            ("performance", [
                {"type": "p", "text": "说明中提到序号 99，无对应原件。"},
                {"type": "group", "group_id": "G003", "caption": f"序号 {one}：项目原件"},
                {"type": "evidence", "evidence_id": "E004", "caption": f"序号 {one}：同组另一证明页"},
                {"type": "evidence", "evidence_id": "E001", "caption": "序号 99：营业执照原件"},
            ]),
            ("performance-cont", [
                {"type": "heading", "text": f"序号 {two}：项目原件"},
                {"type": "evidence", "evidence_id": "E005", "caption": "业绩合同原件"},
            ]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "G004缺合同签章页与发票，待补。"}])],
    }
    result = guardrail.verify_semi_finished(None, docs, semi_env[2], "测试")
    findings = [finding for finding in result["findings"] if finding["rule"] == "performance_attachment_order"]
    assert len(findings) == int(one > two)
    if findings:
        assert findings[0]["doc"] == "bid"
        assert findings[0]["key"] == "performance-cont"
        assert str(one) in findings[0]["issue"] and str(two) in findings[0]["issue"]


@pytest.mark.parametrize("block,blocked", [
    ({"type": "p", "text": "投标人（盖章"}, True),
    ({"type": "table", "rows": [["项目", "法定代表人签字("]]}, True),
    ({"type": "p", "text": "授权代表签字)"}, True),
    ({"type": "p", "text": "投标人（盖章）"}, False),
    ({"type": "p", "text": "1）资格说明"}, False),
    ({"type": "p", "text": "适用区间 (0, 1]"}, False),
])
def test_parenthesis_guard_only_blocks_confident_template_truncation(semi_env, block, blocked):
    docs = {
        "bid": [("toc", [{"type": "toc"}]), ("signature", [block])],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "投标人（盖章"}])],
    }
    result = guardrail.verify_semi_finished(None, docs, semi_env[2], "测试")
    findings = [finding for finding in result["findings"] if finding["rule"] == "template_parenthesis_truncation"]
    assert len(findings) == int(blocked)
    assert all(finding["doc"] == "bid" and finding["key"] == "signature" for finding in findings)


def test_business_prompt_requires_empty_forms_calibrated_reflow_and_ordered_attachments():
    prompt = Path(draft.__file__).with_name("business-semi-finished.zh.md").read_text(encoding="utf-8")
    lines = prompt.splitlines()
    empty_form = next(line for line in lines if "附表" in line and "可编辑" in line)
    assert all(text in empty_form for text in ("source_table", "留空", "省略", "文字", "“无”"))
    reflow = next(line for line in lines if "bid_tender_docx" in line and "模板缓存" in line)
    assert all(text in reflow for text in ("签章", "原列", "重排", "table", "校对", "差异", "保留 PDF 原表"))
    attachment = next(line for line in lines if "业绩" in line and "挂载" in line and "递增" in line)
    assert all(text in attachment for text in ("汇总表", "序号", "范围", "严格", "group", "evidence"))
    assert "连续通读" in prompt and "暂估" in prompt and "否决" in prompt
    assert "或" in prompt and "近 6 个月" in prompt
    assert "示范库" not in prompt and "示范子集" not in prompt
    formula = next(line for line in lines if "评审公式" in line)
    assert all(term in formula for term in ("报价章", "待办与风险清单", "超限", "格式不符", "无效后果",
                                            "严禁代算自评分", "含税金额", "税率", "不含税金额", "税额", "槽位"))
    eligibility = next(line for line in lines if "合同履约义务" in line)
    assert all(term in eligibility for term in ("开工或履约阶段", "劳动合同", "安全协议", "不得并入投标一票否决补件"))


def test_guardrail_blocks_missing_veto_fixed_amount_and_clears_when_covered(semi_env, monkeypatch):
    loaded = knowledge._knowledge()
    monkeypatch.setattr(
        loaded,
        "_page_texts",
        [
            "第一章 询比公告\n最高投标限价（采购控制价）：584,471.04 元（含9%增值税）。",
            "第五章 工程量清单\n临时占地及青苗补偿费暂估价 34,608 元，必须按此金额计入总报价，不按此金额填报将否决其响应。",
        ],
    )
    base_docs = {
        "bid": [
            ("toc", [{"type": "toc"}]),
            ("quote", [{"type": "p", "text": "采购控制价 584,471.04 元，具体报价【待办-P1：填写报价】。"}]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "P1：请造价人员填报综合单价，总价不超限价。"}])],
    }
    blocked = guardrail.verify_semi_finished(None, base_docs, semi_env[2], "测试")
    fixed_findings = [f for f in blocked["findings"] if f["rule"] == "missing_mandatory_fixed_amount"]
    assert len(fixed_findings) == 1
    assert fixed_findings[0]["location"] == "tender:page:2"
    assert "34,608" in fixed_findings[0]["issue"]
    assert "584,471" not in fixed_findings[0]["issue"]

    covered_docs = {
        "bid": base_docs["bid"],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}, {"type": "p", "text": "P0：原件第2页临时占地及青苗补偿费暂估价 34608 元必须按原文计入，不得修改。"}])],
    }
    cleared = guardrail.verify_semi_finished(None, covered_docs, semi_env[2], "测试")
    assert not [f for f in cleared["findings"] if f["rule"] == "missing_mandatory_fixed_amount"]


def test_landscape_table_pulls_adjacent_heading_into_landscape_section(tmp_path):
    t1 = {"type": "table", "rows": _table_fixture(8), "landscape": True}
    t2 = {"type": "table", "rows": _table_fixture(8), "landscape": True}
    blocks = [
        {"type": "p", "text": "纵向正文"},
        {"type": "heading", "text": "附表一 拟投入设备表", "level": 2},
        t1,
        {"type": "heading", "text": "附表二 试验检测仪器表", "level": 2},
        t2,
        {"type": "p", "text": "表后纵向正文", "page_break_before": True},
    ]
    target = tmp_path / "landscape-headings.docx"
    draft._render("bid", [("org", blocks)], target, "测试")
    doc = Document(target)
    assert [sec.orientation for sec in doc.sections] == [
        WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT,
    ]
    body = list(doc.element.body)
    breaks = [i for i, child in enumerate(body) if child.xpath("./w:pPr/w:sectPr")]
    by_text = {p.text: p for p in doc.paragraphs}
    assert breaks[0] < body.index(by_text["附表一 拟投入设备表"]._p) < body.index(doc.tables[0]._tbl)
    assert body.index(doc.tables[0]._tbl) < body.index(by_text["附表二 试验检测仪器表"]._p) < body.index(doc.tables[1]._tbl) < breaks[1]
    assert by_text["附表一 拟投入设备表"].paragraph_format.keep_with_next is True
    assert by_text["附表二 试验检测仪器表"].paragraph_format.keep_with_next is True


@pytest.mark.parametrize("length,page_break,grouped", [(260, False, True), (261, False, False), (24, True, False)])
def test_landscape_table_pulls_in_only_an_adjacent_short_note(tmp_path, length, page_break, grouped):
    text = "说" * length
    blocks = [
        {"type": "p", "text": "纵向正文"},
        {"type": "heading", "text": "宽表标题"},
        {"type": "p", "text": text, "page_break_before": page_break},
        {"type": "table", "rows": _table_fixture(8), "landscape": True},
    ]
    target = tmp_path / "landscape-note.docx"
    draft._render("bid", [("table_section", blocks)], target, "测试")
    doc = Document(target)
    assert [section.orientation for section in doc.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE]
    body = list(doc.element.body)
    boundary = next(i for i, child in enumerate(body) if child.xpath("./w:pPr/w:sectPr"))
    paragraphs = {p.text: p for p in doc.paragraphs}
    assert body.index(paragraphs["纵向正文"]._p) < boundary < body.index(doc.tables[0]._tbl)
    for candidate in (paragraphs["宽表标题"], paragraphs[text]):
        assert (body.index(candidate._p) > boundary) is grouped
        assert (candidate.paragraph_format.keep_with_next is True) is grouped


def test_cover_long_signature_line_keeps_sixteen_point_songti(semi_env):
    cover = [
        {"type": "title", "text": "响应文件"},
        {"type": "title", "text": "南昌输气分公司西二线干线昌北-吉安段增加排流项目"},
        {"type": "p", "text": "响应人：青岛雅合科技发展有限公司（盖单位章）"},
        {"type": "p", "text": "法定代表人（单位负责人）或委托代理人：＿＿＿＿＿＿（签字）"},
    ]
    target = semi_env[0] / "cover-compact-meta.docx"
    draft._render("bid", [("cover", cover)], target, "南昌输气分公司西二线干线昌北-吉安段增加排流项目")
    doc = Document(target)
    sig_para = next(p for p in doc.paragraphs if "委托代理人" in p.text)
    size, font = _visible_typeface(sig_para)
    assert size == 16 and font == "宋体"


def test_priority_tags_cover_fills_and_cells_preserving_original_terminology():
    docs = {"bid": [("form", [{"type": "p", "text": "术语【合同生效日】 【待办-P2：补页】【待经办核对】"},
                             {"type": "table", "rows": [["【有／无关联】", "【待办-P1:确认】"]]},
                             {"type": "source_table", "fills": [[0, 0, "【待报价】"], [0, 1, "【待办-P0：补件】"]]},
                             {"type": "p", "text": "【待办-P4：处理】【待办-P2：】"}])],
            "issues": [("list", [{"type": "p", "text": "补页"}])]}
    findings = []
    assert guardrail._check_todo_markers(docs, findings) == {"P0": 1, "P1": 1, "P2": 1, "P3": 0}
    assert {finding.get("matched") for finding in findings} == {
        "【待经办核对】", "【有／无关联】", "【待报价】", "【待办-P4：处理】", "【待办-P2：】", None}
    assert findings[-1]["rule"] == "todo_clearance_notice"


def test_priority_markers_preserve_commitment_and_score_boundaries(equipment_tender):
    docs = _equipment_bid()
    marker = "【待办-P1：核查原件是否明确18个月质保期】"
    docs["bid"].append(("service", [{"type": "heading", "text": "售后服务承诺（格式自拟）"},
                                    {"type": "p", "text": marker},
                                    {"type": "table", "rows": [["项目", "自评分"], ["维护", "【待办-P1：经办核算】"]]}]))
    result = guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")
    assert [f["rule"] for f in result["findings"]] == ["empty_shell_mandatory_self_draft"]
    docs["bid"][-1][1].append({"type": "p", "text": "质保期内我方负责免费修复设备缺陷。" + marker})
    assert guardrail.verify_semi_finished(None, docs, equipment_tender, "设备供货")["passed"]


def test_merged_sections_price_and_fine_navigation(semi_env, monkeypatch):
    loaded = knowledge._knowledge()
    monkeypatch.setattr(loaded, "_page_texts", [
        "价格评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 总报价 | 按报价公式评审 | 40",
    ])
    docs = _equipment_bid()
    rows = docs["bid"][1][1][1]["rows"]
    docs["bid"][1][1][0]["text"] = "详细评审导航表"
    rows.extend([["价格", "", "", ""], ["总报价", "依公式", "40", "[[link:price|报价表]] 第 [[page:price]] 页"]])
    docs["bid"].append(("price", [{"type": "heading", "text": "报价表"}]))
    assert "价格" in guardrail._evaluation_sources(loaded)
    assert guardrail.verify_semi_finished(None, docs, semi_env[2], "设备供货")["passed"]
    rows[-1][-1] = "[[link:missing|报价表]] 第 [[page:price]] 页"
    findings = guardrail.verify_semi_finished(None, docs, semi_env[2], "设备供货")["findings"]
    assert {"review_navigation", "dangling_pageref"} == {f["rule"] for f in findings}


def test_coarse_review_links_require_alternative_child_bookmarks(semi_env):
    rows = [["评审项目", "本稿对应位置与页码"],
            *[[label, "[[link:proof|资格章]]（第 [[page:proof]] 页）"] for label in ("登记", "财务", "既往项目")]]
    docs = {"bid": [("toc", [{"type": "toc"}]), ("index", [{"type": "table", "rows": rows}]),
                    ("proof", [{"type": "heading", "text": "资格章"},
                               {"type": "heading", "level": 2, "anchor": "finance", "text": "财务"},
                               {"type": "heading", "level": 2, "anchor": "history", "text": "既往项目"}])],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]}
    finding, = guardrail.verify_semi_finished(None, docs, semi_env[2], "咨询投标")["findings"]
    assert finding["rule"] == "review_navigation" and "3 个评审项目" in finding["issue"]
    rows[-1][-1] = "[[link:history|既往项目]] 第 [[page:history]] 页"
    assert guardrail.verify_semi_finished(None, docs, semi_env[2], "咨询投标")["passed"]


def test_chinese_table_prefixes_benwenjian_header_and_preliminary_group_prefix(semi_env, monkeypatch):
    loaded = knowledge._knowledge()
    monkeypatch.setattr(loaded, "_page_texts", [
        "附表1 初步评审表\n序号 | 评审项目 | 评审标准\n1 | 响应人名称 | 与营业执照一致\n2 | 营业执照 | 有效执照",
        "价格评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 总报价 | 依报价公式 | 30\n"
        "商务评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 投标单位业绩 | 至少1项 | 12",
    ])
    monkeypatch.setattr(loaded, "_page_grids", lambda number, source_id=None: [])
    docs = {
        "bid": [
            ("toc", [
                {"type": "heading", "text": "目　录"},
                {"type": "toc"},
                {"type": "p", "text": "表一、初步评审（形式、资格、响应性）索引"},
                {"type": "table", "rows": [
                    ["序号", "评审项目", "评审标准", "本文件对应位置"],
                    ["1", "形式评审—响应人名称", "与营业执照一致", "[[link:company|公司基本情况]]（第 [[page:company]] 页）"],
                    ["2", "资格评审—营业执照", "有效执照", "[[link:license|营业执照]]（第 [[page:license]] 页）"],
                ]},
                {"type": "p", "text": "表二之一、价格部分详细评分表"},
                {"type": "table", "rows": [
                    ["序号", "评审项目", "评审标准", "标准分", "本文件对应位置"],
                    ["1", "总报价", "依报价公式", "30", "[[link:price|报价表]]（第 [[page:price]] 页）"],
                ]},
                {"type": "p", "text": "表二之二、商务部分（满分12分）评审索引"},
                {"type": "table", "rows": [
                    ["序号", "评审项目", "评审标准", "标准分", "本文件对应位置"],
                    ["1", "投标单位业绩", "至少1项", "12", "[[link:perf|业绩材料]]（第 [[page:perf]] 页）"],
                ]},
            ]),
            ("company", [{"type": "heading", "text": "公司基本情况"}, {"type": "heading", "level": 2, "anchor": "license", "text": "营业执照"}]),
            ("price", [{"type": "heading", "text": "报价表"}]),
            ("perf", [{"type": "heading", "text": "业绩材料"}]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    res = guardrail.verify_semi_finished(None, docs, semi_env[2], "巡检投标")
    assert res["passed"], res["findings"]
    assert guardrail._evaluation_navigation_dimension("表1 初步评审表（废标一览表）对照") == "初步评审"
    assert guardrail._evaluation_navigation_dimension("表2 详细评审表（价格／商务／技术）对照") == "详细评审"
    docs["bid"][0][1][-1]["rows"][1][-1] = "见第 8 页"
    bad = guardrail.verify_semi_finished(None, docs, semi_env[2], "巡检投标")
    assert not bad["passed"] and any(f["rule"] == "review_navigation" for f in bad["findings"])


def test_structural_eval_column_repeated_banner_and_quoted_todo_literal(semi_env, monkeypatch):
    loaded = knowledge._knowledge()
    monkeypatch.setattr(loaded, "_page_texts", [
        "价格评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 总报价 | 依报价公式 | 30\n"
        "商务评分表\n序号 | 评审项目 | 评审标准 | 分值\n1 | 投标单位业绩 | 至少1项 | 12",
    ])
    monkeypatch.setattr(loaded, "_page_grids", lambda number, source_id=None: [])
    # Non-standard column header "详见处" and repeated-label banner row are recognized structurally.
    docs = {
        "bid": [
            ("toc", [
                {"type": "heading", "text": "目　录"},
                {"type": "toc"},
                {"type": "p", "text": "定稿前检索“【待办-P”应清零。"},
                {"type": "heading", "level": 2, "text": "表2　详细评审索引（价格、商务）"},
                {"type": "table", "rows": [
                    ["序号", "评审项目", "评审标准", "标准分", "详见处"],
                    ["价格部分详细评分表（价格评审合计30分）", "价格部分", "价格部分", "价格部分", "价格部分"],
                    ["1", "总报价", "依报价公式", "30", "[[link:price|报价表]]（第 [[page:price]] 页）"],
                    ["商务部分详细评分表（商务评审合计12分）", "商务部分", "商务部分", "商务部分", "商务部分"],
                    ["2", "投标单位业绩", "至少1项", "12", "[[link:perf|业绩材料]]（第 [[page:perf]] 页）"],
                ]},
            ]),
            ("price", [{"type": "heading", "text": "报价表"}]),
            ("perf", [{"type": "heading", "text": "业绩材料"}]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    res = guardrail.verify_semi_finished(None, docs, semi_env[2], "巡检投标")
    assert res["passed"], res["findings"]
    assert res["tier_counts"] == {"hard": 0, "soft_high_risk": 0, "soft_warning": 0}
    assert res["degradable"] is False

    # When a table has non-standard header AND zero refs, diagnostic hint names the skipped table header.
    docs["bid"][0][1][-1]["rows"][2][-1] = "见第 4 页"
    docs["bid"][0][1][-1]["rows"][4][-1] = "见第 9 页"
    skipped = guardrail.verify_semi_finished(None, docs, semi_env[2], "巡检投标")
    assert not skipped["passed"]
    assert any("详见处" in f["action"] for f in skipped["findings"] if f["rule"] == "missing_evaluation_index_table")

    # Preflight summary is exposed on bid_sources_list(scope="tender").
    sources = json.loads(knowledge.call("bid_sources_list", {"scope": "tender"})[0]["text"])
    dims = [row["dimension"] for row in sources["writing_preflight"]["evaluation_dimensions"]]
    assert "价格" in dims and "商务" in dims


def test_guardrail_tiers_and_degraded_publish_pinning(semi_env, monkeypatch):
    assert guardrail.rule_tier("dangling_pageref") == "hard"
    assert guardrail.rule_tier("unknown_evidence") == "hard"
    assert guardrail.rule_tier("unknown_future_rule") == "hard"
    for rule in (
        "overreach_qualification", "overreach_score", "overreach_self_score_cell",
        "overreach_qual_status_cell", "unapproved_identity", "unapproved_delivery_commitment",
        "unverified_current_credit", "unapproved_quote",
    ):
        assert guardrail.rule_tier(rule) == "hard", rule
        assert guardrail.summarize_tiers([{"rule": rule}])["degradable"] is False
    assert guardrail.rule_tier("missing_mandatory_fixed_amount") == "soft_high_risk"
    assert guardrail.rule_tier("missing_native_docx_response_form") == "soft_high_risk"
    assert guardrail.rule_tier("cover_date_filled") == "soft_warning"
    assert guardrail.rule_tier("missing_evaluation_index_table") == "soft_warning"

    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "semi_finished")
    draft.call("draft_write", {"doc": "bid", "key": "cover", "order": 1, "blocks": [{"type": "title", "text": "投标文件"}]})
    draft.call("draft_write", {"doc": "bid", "key": "toc", "order": 2, "blocks": [{"type": "toc"}]})
    draft.call("draft_write", {"doc": "bid", "key": "body", "order": 3, "blocks": [{"type": "p", "text": "我方提交商务响应文件。"}]})
    draft.call("draft_write", {"doc": "issues", "key": "todo", "order": 1, "blocks": [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}]})

    soft_review = {
        "passed": False,
        "findings": [
            {"doc": "bid", "key": "cover", "location": "tender:block:3", "rule": "missing_native_docx_response_form",
             "issue": "原表未装配", "action": "补齐原表"},
            {"doc": "bid", "key": "toc", "location": "tender:page:1", "rule": "missing_evaluation_index_table",
             "issue": "缺少导航", "action": "补齐导航"},
        ],
    }
    monkeypatch.setattr(draft, "_review_release", lambda *args: soft_review)
    with pytest.raises(draft.GuardrailRejected) as strict_err:
        draft.call("draft_publish", {"project_title": "降级测试"})
    assert strict_err.value.hard_count == 0 and strict_err.value.soft_count == 2 and strict_err.value.degradable is True

    receipt = draft.publish_current("降级测试", allow_degraded=True)
    assert receipt["guardrail_mode"] == "degraded_with_warnings"
    assert receipt["unresolved_summary"]["tier_counts"] == {"hard": 0, "soft_high_risk": 1, "soft_warning": 1}
    issues_docx = Document(semi_env[2] / "releases" / receipt["version"] / "待办与风险清单.docx")
    assert "发稿检查未自动消解项" in issues_docx.paragraphs[0].text
    assert any("【待办-P0：" in p.text for p in issues_docx.paragraphs)

    hard_review = {
        "passed": False,
        "findings": [
            {"doc": "bid", "key": "toc", "location": "block:1", "rule": "dangling_pageref",
             "issue": "书签断链", "action": "修复书签目标"},
        ],
    }
    monkeypatch.setattr(draft, "_review_release", lambda *args: hard_review)
    with pytest.raises(draft.GuardrailRejected) as hard_err:
        draft.publish_current("红线测试", allow_degraded=True)
    assert hard_err.value.hard_count == 1 and hard_err.value.degradable is False


def test_preliminary_and_detailed_navigation_titles_with_zhuxiang_modifier():
    assert guardrail._evaluation_navigation_dimension("表1 初步评审（废标一览表）逐项导航") == "初步评审"
    assert guardrail._evaluation_navigation_dimension("表1 资格审查标准逐条对照表") == "初步评审"
    assert guardrail._evaluation_navigation_dimension("表2 初步评审与否决项汇总导航") == "初步评审"
    assert guardrail._evaluation_navigation_dimension("表2 详细评审（综合评价法，总分100分）逐项导航") == "详细评审"
    assert guardrail._evaluation_navigation_dimension("技术评分逐项导航表") == "技术"
    assert guardrail._evaluation_navigation_dimension("自评分逐项导航表") == "excluded"


def test_server_second_passed_publish_preserves_receipt_sha256_binding(tmp_path, monkeypatch):
    import hashlib
    import io
    import server

    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    out_dir = tmp_path / "draft"
    receipt_1 = json.dumps({"version": "a" * 64, "files": {"bid": "1"}}, ensure_ascii=False)
    receipt_2 = json.dumps({"version": "b" * 64, "files": {"bid": "2"}}, ensure_ascii=False)
    receipts = iter([receipt_1, receipt_2])

    monkeypatch.setattr(server.draft, "call", lambda name, args: [{"type": "text", "text": next(receipts)}])
    req_lines = "".join(
        json.dumps({"jsonrpc": "2.0", "id": idx, "method": "tools/call",
                    "params": {"name": "draft_publish", "arguments": {"project_title": f"p{idx}"}}}) + "\n"
        for idx in (1, 2)
    ).encode("utf-8")
    out_buf = io.BytesIO()
    fake_in = type("_In", (), {"buffer": io.BytesIO(req_lines)})()
    fake_out = type("_Out", (), {"buffer": out_buf})()
    monkeypatch.setattr(server.sys, "stdin", fake_in)
    monkeypatch.setattr(server.sys, "stdout", fake_out)
    monkeypatch.setenv("DSH_BID_PUBLISH_MODE", "legacy")

    server.run(manifest, out_dir, mode="semi-finished")

    responses = [json.loads(line)["result"] for line in out_buf.getvalue().decode("utf-8").splitlines()]
    assert len(responses) == 2
    assert responses[0]["content"] == [{"type": "text", "text": receipt_1}]
    assert responses[1]["content"][0] == {"type": "text", "text": receipt_2}
    assert len(responses[1]["content"]) == 2
    assert "post_pass_notice" in responses[1]["content"][1]["text"]

    events = [json.loads(line) for line in (out_dir / "tool-events.private.jsonl").read_text(encoding="utf-8").splitlines()]
    expected_1 = hashlib.sha256(json.dumps({"content": [{"type": "text", "text": receipt_1}], "isError": False}, ensure_ascii=False).encode()).hexdigest()
    expected_2 = hashlib.sha256(json.dumps({"content": [{"type": "text", "text": receipt_2}], "isError": False}, ensure_ascii=False).encode()).hexdigest()
    assert events[0]["result_sha256"] == expected_1
    assert "wire_result_sha256" not in events[0]
    assert events[1]["result_sha256"] == expected_2
    assert events[1]["wire_result_sha256"] != expected_2


def test_detailed_table_with_sub_banners_preserves_scope_for_same_named_preliminary_item():
    # Regression for Nanchang run: '业绩要求' appears in both 初步评审 and 详细评审;
    # a '（二）商务部分' banner inside '表2 详细评审表' must NOT drop '业绩要求' when
    # sources only splits into {'初步评审', '详细评审'}.
    sources = {
        "初步评审": {"items": {"业绩要求": "业绩要求", "营业执照": "营业执照"}, "sources": {}},
        "详细评审": {"items": {"业绩要求": "业绩要求", "响应人信誉": "响应人信誉"}, "sources": {}},
    }
    docs = {
        "bid": [
            ("index", [
                {"type": "heading", "level": 1, "text": "评审索引"},
                {"type": "heading", "level": 2, "text": "表1 初步评审表"},
                {"type": "table", "rows": [
                    ["序号", "评审项目", "评审标准", "标准分", "本稿对应位置与页码"],
                    ["1", "营业执照", "有效营业执照", "—", "见 [[link:ch6_qual|6.1 营业执照]]（第 [[page:ch6_qual]] 页）"],
                    ["2", "业绩要求", "至少1项", "—", "见 [[link:ch6_perf|6.3 业绩]]（第 [[page:ch6_perf]] 页）"],
                ]},
                {"type": "heading", "level": 2, "text": "表2 详细评审表（价格、商务、技术分节）"},
                {"type": "table", "rows": [
                    ["序号", "评审项目", "评审标准", "标准分", "本稿对应位置与页码"],
                    ["（二）商务部分（权重30%）", "", "", "", ""],
                    ["1", "业绩要求", "另行提供≥200万得20分", "60", "见 [[link:ch6_perf|6.3 业绩]]（第 [[page:ch6_perf]] 页）"],
                    ["2", "响应人信誉", "无行政处罚", "5", "见 [[link:ch6_credit|6.7 信誉]]（第 [[page:ch6_credit]] 页）"],
                ]},
            ]),
            ("ch6_qual", [{"type": "heading", "level": 2, "text": "6.1 营业执照"}]),
            ("ch6_perf", [{"type": "heading", "level": 2, "text": "6.3 业绩"}]),
            ("ch6_credit", [{"type": "heading", "level": 2, "text": "6.7 信誉"}]),
        ]
    }
    findings = []
    linked = guardrail._evaluation_navigation(docs, None, sources, findings)
    assert findings == []
    assert ("初步评审", "业绩要求") in linked
    assert ("详细评审", "业绩要求") in linked
    assert ("详细评审", "响应人信誉") in linked


def test_cert_keywords_family_or_and_summary_audit_pages_and_personnel_counts():
    import package_index

    assert package_index.cert_keywords_match("AMPP NACE CP2 阴极保护技术证书", ["CP2", "CP3", "CP4"])
    assert not package_index.cert_keywords_match("AMPP NACE CP1 阴极保护测试员", ["CP2", "CP3", "CP4"])
    assert package_index.cert_keywords_match("高级工程师 AMPP CP3 安全生产考核合格证", ["CP2", "CP3", "安全"])
    assert not package_index.cert_keywords_match("高级工程师 AMPP CP3", ["CP2", "CP3", "安全"])
    assert package_index.cert_keywords_match("山东省中级职称证书", ["中级", "高级"])

    # 8-page audit report must expose all 8 evidence_ids (no silent [:4] truncation);
    # 15-page audit report slices to 12 and marks evidence_ids_truncated=True.
    groups = {
        "G-aud8": {"group_id": "G-aud8", "category": "financial_audit", "title": "2024审计", "evidence_ids": [f"E8-{i}" for i in range(8)]},
        "G-aud15": {"group_id": "G-aud15", "category": "financial_audit", "title": "2025审计", "evidence_ids": [f"E15-{i}" for i in range(15)]},
        "G-p1": {"group_id": "G-p1", "category": "personnel_social_security", "title": "高工甲 · 人员资质", "evidence_ids": ["EP1"]},
        "G-p2": {"group_id": "G-p2", "category": "personnel_social_security", "title": "中工乙 · 人员资质", "evidence_ids": ["EP2"]},
    }
    evidence = {
        **{f"E8-{i}": {"evidence_id": f"E8-{i}", "group_id": "G-aud8", "category": "financial_audit", "title": "审计", "description": ""} for i in range(8)},
        **{f"E15-{i}": {"evidence_id": f"E15-{i}", "group_id": "G-aud15", "category": "financial_audit", "title": "审计", "description": ""} for i in range(15)},
        "EP1": {"evidence_id": "EP1", "group_id": "G-p1", "category": "personnel_social_security", "title": "高工甲",
                "description": "人员姓名：高工甲 | 证书名称：AMPP CP3 阴极保护技术证书 | 资质/职称等级：高级职称 | 页面/文件角色：劳动合同、社保证明",
                "structured_facts": {"employment_status": "active", "dispatch_status": "available"}},
        "EP2": {"evidence_id": "EP2", "group_id": "G-p2", "category": "personnel_social_security", "title": "中工乙",
                "description": "人员姓名：中工乙 | 证书名称：AMPP CP2 阴极保护技术证书 | 资质/职称等级：中级职称",
                "structured_facts": {"employment_status": "active", "dispatch_status": "available"}},
    }
    idx = package_index.PackageIndex(groups, evidence)
    summary = idx.summary()
    creds = {c["group_id"]: c for c in summary["core_credentials"]}
    assert creds["G-aud8"]["page_count"] == 8 and len(creds["G-aud8"]["evidence_ids"]) == 8
    assert "evidence_ids_truncated" not in creds["G-aud8"]
    assert creds["G-aud15"]["page_count"] == 15 and len(creds["G-aud15"]["evidence_ids"]) == 12
    assert creds["G-aud15"]["evidence_ids_truncated"] is True
    assert summary["personnel"]["available_total"] == 2
    assert summary["personnel"]["available_senior_title"] == 1
    assert summary["personnel"]["available_intermediate_title"] == 1
    assert summary["personnel"]["available_with_labor_and_ss"] == 1

    # search_personnel with tiered CP cert_keywords returns both CP2 and CP3 holders
    res = idx.search_personnel(cert_keywords=["CP2", "CP3", "CP4"])
    assert {it["group_id"] for it in res["items"]} == {"G-p1", "G-p2"}


def test_bid_internal_meta_leakage_blocks_unmarked_notes_and_allows_clean_bid_or_issues(semi_env):
    assert guardrail.rule_tier("bid_internal_meta_leakage") == "soft_warning"
    leaky_docs = {
        "bid": [
            ("toc", [
                {"type": "toc"},
                {"type": "p", "text": "说明：本目录为 Word 自动目录域（定稿前在 WPS 中刷新域后生效）。"},
            ]),
            ("ch2_biz", [
                {"type": "heading", "level": 1, "text": "二、商务文件"},
                {"type": "p", "text": "【依据】采购文件第五章“二、商务文件”（DOCX 块 541—838）。商务文件按分标制作，“商务文件”端口仅上传商务文件目录。"},
                {"type": "p", "text": "【适用说明，照采购文件第五章】如谈判过程中响应供应商需授权代表全权处理，需出具本委托书。"},
                {"type": "p", "text": "价格权重30分（Sheet1!B68 权重比例，请经办按原表格式复核）。"},
                {"type": "p", "text": "库内审计报告缺页情况（已按 bid_company_group 核对的 page_count 列明，未误报页数）。"},
                {"type": "p", "text": "是否满足由经办及评审核定，本文件不作结论。"},
                {"type": "p", "text": "【待办-P1：决定是否增加该项服务，定稿时删除提示。】——采购文件未约定增强条件，本稿据“无原件依据不自写”原则未写入。"},
            ]),
        ],
        "issues": [
            ("todo", [
                {"type": "p", "text": guardrail.TODO_CLEAR_NOTICE},
                {"type": "p", "text": "【依据】采购文件第五章（DOCX 块 541—838，谈判!H62）；本文件不作结论；bid_company_group 核对 page_count。"},
            ]),
        ],
    }
    res = guardrail.verify_semi_finished(None, leaky_docs, semi_env[2], "测试")
    leak_locs = [
        (f["doc"], f["key"], f["location"])
        for f in res["findings"]
        if f["rule"] == "bid_internal_meta_leakage"
    ]
    refresh_locs = [
        (f["doc"], f["key"], f["location"])
        for f in res["findings"]
        if f["rule"] == "stale_field_refresh_note"
    ]
    # All 6 leaky paragraphs in ch2_biz + TOC meta paragraph must be caught; issues doc must NEVER be flagged.
    assert ("bid", "toc", "block:2") in refresh_locs
    assert ("bid", "toc", "block:2") in leak_locs
    assert {loc for _, k, loc in leak_locs if k == "ch2_biz"} == {
        "block:2", "block:3", "block:4", "block:5", "block:6", "block:7",
    }
    assert not any(doc == "issues" for doc, _, _ in leak_locs)

    # Clean formal bid with standard highlighted TODO tags & verbatim template option labels passes cleanly.
    clean_docs = {
        "bid": [
            ("toc", [{"type": "toc"}]),
            ("ch2_biz", [
                {"type": "heading", "level": 1, "text": "二、商务文件"},
                {"type": "p", "text": "【1.不存在相关情形的适用】截至首次响应截止日，本企业不存在相关情形。"},
                {"type": "p", "text": "【待办-P1：经办核实后择一适用并删除不适用的一项】"},
                {"type": "p", "text": "我方承诺严格按照采购文件及合同要求履行全部服务义务，投标报价为【待办-P1：核填含税报价】元。"},
            ]),
        ],
        "issues": leaky_docs["issues"],
    }
    clean_res = guardrail.verify_semi_finished(None, clean_docs, semi_env[2], "测试")
    assert not [f for f in clean_res["findings"] if f["rule"] in {"bid_internal_meta_leakage", "stale_field_refresh_note"}]

