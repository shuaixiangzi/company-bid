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
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
from reportlab.pdfgen.canvas import Canvas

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


def test_package_index_distinguishes_contract_stamp_from_acceptance_and_cross_links_pm(semi_env):
    summary = _kcall("bid_company_archive_summary")
    assert summary["performances"]["total"] == 2
    assert summary["performances"]["with_contract_stamp"] == 1  # G003 only; G004 only has acceptance!
    assert summary["performances"]["with_acceptance"] == 1
    assert summary["performances"]["with_invoice"] == 0
    assert "示范" in summary["archive_scope_note"]

    stamped = _kcall("bid_company_search_performances", require_contract_stamp=True)
    assert [it["group_id"] for it in stamped["items"]] == ["G003"]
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
    assert "批量规模" in idx.summary()["archive_scope_note"]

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
            ["企业业绩", "6", "【待经办核算】", "[[page:perf]]"],
            ["技术方案（本阶段留空）", "30", "待编", "[[page:tech]]"],
        ]},
        {"type": "table", "rows": [
            ["评审因素", "状态"],
            ["境内注册营业执照（统一社会信用代码91000000000000000X）", "满足"],
            ["同类业绩要求", "候选在册，G004缺合同签章页及发票，暂不足以认定资格满足"],
        ]},
    ], order=3)
    _dwrite("bid", "perf", [
        {"type": "heading", "level": 1, "text": "企业业绩候选"},
        {"type": "p", "text": "交货期存在原文口径张力（8周与3年分批），能否同时满足须以采购人澄清为准，本稿填位留待【待澄清后经办填写】。"},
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
        {"type": "table", "rows": [
            ["优先级", "事项", "说明"],
            ["P0", "补齐业绩合同签章页与发票", "G004缺合同签署页与发票；当前受限于示范库范围，扩库后可补配"],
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
        "issues": [("todo", [{"type": "p", "text": "待办事项"}])],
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
        if command.split()[0] in {"PAGE", "NUMPAGES", "PAGEREF", "TOC"}:
            draft._block(target, block, draft.DocumentStyle())
            assert target.element.body.xpath(".//w:fldSimple | .//w:instrText")
        else:
            with pytest.raises(ValueError, match="bid_tender_docx.*table"):
                draft._block(target, block, draft.DocumentStyle())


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
        block.update(page=1, table=1, fills=[[0, 0, "改填值"]])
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
            "issues": [("todo", [{"type": "p", "text": "待核"}])]}
    findings = guardrail.verify_semi_finished(None, docs, semi_env[2], "测试")["findings"]
    dates = [item for item in findings if item["rule"] == "cover_date_filled"]
    assert len(dates) == int(blocked)
    assert all(item["key"] == "cover" for item in dates)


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
