"""Comprehensive offline tests for the 4-stage Standalone Final Bid Audit architecture:
  1. Single-pass unified DocumentManifest & XML-clean read_bid_table (DOCX + PDF)
  2. Strict dual-track privacy isolation (business vs anonymous pricing)
  3. Strictly blind heterogeneous vision verification + zero-cost auto-guards
  4. Real tender search with page+1 footnote retention & adjacent-image lookup
  5. End-to-end 4-stage orchestration with Split-Track Fast Arbiters & local regex blocker demotion
  6. Graceful degradation + foundational parser bugfix regressions
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
from typing import Any

from docx import Document
from PIL import Image
import pytest

from company_bid.platform import audit_evidence_pipeline as aep
from company_bid.platform import final_bid_ai_review as ai_mod
from company_bid.platform import final_bid_audit as fba
from company_bid.platform import standalone_bid_audit as sba
from company_bid.platform import standalone_llm_auditor as sla
from company_bid.storage import LocalStore


def _png_bytes(w: int = 800, h: int = 600, color: tuple[int, int, int] = (240, 240, 245)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _mock_openai_json(payload_obj: dict[str, Any]) -> bytes:
    body = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": json.dumps(payload_obj, ensure_ascii=False),
                },
            }
        ],
        "usage": {
            "prompt_tokens": 500,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 500,
            "completion_tokens": 200,
            "total_tokens": 700,
        },
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------------------
# 1. Unified DocumentManifest, XML-clean Table Read & Non-Silent Handoff Roadsigns
# ---------------------------------------------------------------------------

def test_manifest_xml_clean_table_preserves_adjacent_identical_numbers_and_dedupes_merges():
    """XML `<w:tc>`-aware read_bid_table MUST keep `12 | 12 | 24` while collapsing true horizontal merges."""
    doc = Document()
    doc.add_heading("十四、施工组织设计", level=1)
    doc.add_heading("（一）工程概况与主要工程量", level=2)
    doc.add_paragraph("本工程包含24处防腐层开挖点位。")
    tbl = doc.add_table(rows=3, cols=6)
    # Row 0: merge col 0..5 as title banner
    tbl.rows[0].cells[0].merge(tbl.rows[0].cells[5])
    tbl.rows[0].cells[0].text = "主要工程量汇总表"
    # Row 1: header
    for i, h in enumerate(["序号", "项目名称", "单位", "长郴线", "潜湘线", "合计"]):
        tbl.rows[1].cells[i].text = h
    # Row 2: distinct adjacent cells with identical numeric string "12" and "12"!
    for i, v in enumerate(["1", "测量定位", "处", "12", "12", "24"]):
        tbl.rows[2].cells[i].text = v

    view = fba._extract_document_view(doc)
    corpus = aep.build_audit_evidence_corpus(
        view=view,
        source_format="docx",
        specialist_tables=sla._classify_specialist_table_indices(view),
    )

    res = corpus.read_bid_table(1, mode="business")
    assert res["status"] == "ok"
    assert res["rows"][0] == ["主要工程量汇总表"]  # true horizontal merge collapsed cleanly
    assert res["rows"][2] == ["1", "测量定位", "处", "12", "12", "24"]  # distinct `12 | 12` preserved!


def test_pack_final_bid_digest_emits_explicit_table_handoff_roadsigns_never_silent_drops():
    """Commercial digest retains non-pricing forms (Table 1 & 3) AND injects explicit roadsigns for excluded pricing tables."""
    doc = Document()
    doc.add_heading("评审索引表", level=1)
    doc.add_heading("初步评审索引表", level=2)
    t1 = doc.add_table(rows=3, cols=3)
    for r, vals in enumerate([["评审因素", "偏离情况", "页码"], ["报价函签字盖章", "完全响应", "P1"], ["资格要求", "完全响应", "P74"]]):
        for c, v in enumerate(vals):
            t1.rows[r].cells[c].text = v

    doc.add_heading("一、报价函", level=1)
    doc.add_paragraph("我方愿意以总报价人民币 709522.16 元按合同约定完成承包工程。")
    doc.add_heading("（二）投标函附录", level=2)
    t2 = doc.add_table(rows=2, cols=3)
    for r, vals in enumerate([["序号", "条款内容", "约定内容"], ["1", "项目经理", "王力志"]]):
        for c, v in enumerate(vals):
            t2.rows[r].cells[c].text = v

    doc.add_heading("六、报价一览表", level=1)
    t3 = doc.add_table(rows=3, cols=3)
    for r, vals in enumerate([["序号", "项目名称", "不含税金额（元）"], ["1", "工程费用", "530937.76"], ["合计", "不含税总价", "650937.76"]]):
        for c, v in enumerate(vals):
            t3.rows[r].cells[c].text = v

    view = fba._extract_document_view(doc)
    digest = ai_mod._pack_final_bid_digest(view, source_format="docx", exclude_pricing_tables=True)
    # Table 1 & Table 2 MUST stay visible
    locs = [t["location"] for t in digest["key_tables"]]
    assert any("表1" in loc for loc in locs)
    assert any("表2" in loc for loc in locs)
    # Table 3 (pricing) MUST NOT be silently dropped: explicit non-empty handoff roadsign emitted!
    handoffs = digest["table_handoffs"]
    assert any("表3" in h and "非空" in h and "并非空白" in h for h in handoffs)
    # Zero bid price leaked!
    ai_mod.verify_no_bid_pricing_leaked(digest)


# ---------------------------------------------------------------------------
# 2. Strict Dual-Track Privacy Isolation
# ---------------------------------------------------------------------------

def test_dual_track_privacy_fences_block_cross_track_leaks():
    """Business track never reads raw pricing tables; pricing track never reads identity/personnel/images."""
    doc = Document()
    doc.add_heading("六、报价一览表", level=1)
    tp = doc.add_table(rows=2, cols=3)
    for r, vals in enumerate([["项目名称", "不含税总报价", "含税总报价"], ["青岛雅合测试项目", "650937.76", "709522.16"]]):
        for c, v in enumerate(vals):
            tp.rows[r].cells[c].text = v

    doc.add_heading("十五、项目管理机构", level=1)
    doc.add_paragraph("项目管理机构组成表")
    ts = doc.add_table(rows=4, cols=3)
    for r, vals in enumerate([["序号", "姓名", "拟任职务"], ["1", "王力志", "项目经理"], ["2", "朱桂伟", "技术负责人"], ["3", "孙善飞", "安全负责人"]]):
        for c, v in enumerate(vals):
            ts.rows[r].cells[c].text = v

    view = fba._extract_document_view(doc)
    spec_tables = sla._classify_specialist_table_indices(view)
    assert 1 in spec_tables["pricing"]
    assert 2 in spec_tables["personnel"]

    id_terms = sla._collect_pricing_identity_terms(
        view, {}, company_name="青岛雅合科技发展有限公司", project_name="青岛雅合测试项目",
        declared_roles={"项目负责人": ["王力志", "朱桂伟", "孙善飞"]},
    )
    corpus = aep.build_audit_evidence_corpus(
        view=view,
        source_format="docx",
        ocr_pages=[{
            "candidate_id": "img_001", "order_index": 1, "chapter": "八、营业执照",
            "location": "第1张附图", "image_px": [1200, 900], "bucket": "qualification",
            "doc_kind": "qualification", "redacted_excerpt": "青岛雅合科技发展有限公司",
        }],
        proof_image_bytes={"img_001": _png_bytes()},
        specialist_tables=spec_tables,
        identity_terms=id_terms,
        anonymizer=lambda s: sla._anonymize_pricing_text(s, id_terms),
    )

    # Business track asking for pricing table -> gets roadsign only, ZERO amounts!
    biz_t1 = corpus.read_bid_table(1, mode="business")
    assert biz_t1["status"] == "handoff_roadsign"
    assert "650937.76" not in json.dumps(biz_t1, ensure_ascii=False)
    assert "709522.16" not in json.dumps(biz_t1, ensure_ascii=False)

    # Pricing track asking for personnel table -> blocked by privacy fence!
    pr_t2 = corpus.read_bid_table(2, mode="pricing")
    assert pr_t2["status"] == "blocked_by_privacy_fence"
    assert "王力志" not in json.dumps(pr_t2, ensure_ascii=False)

    # Pricing track reading pricing table -> anonymized cleanly, passes hard identity gate!
    pr_t1 = corpus.read_bid_table(1, mode="pricing")
    assert pr_t1["status"] == "ok"
    assert "709522.16" in json.dumps(pr_t1, ensure_ascii=False)
    sla.verify_no_identity_leaked_in_pricing_payload(pr_t1, id_terms)

    # Pricing track ignores image vision & adjacent-image requests
    pr_res, pr_meta = aep.execute_evidence_requests(
        corpus,
        [
            aep.AuditEvidenceRequest(action="inspect_image_vision", target="img_001"),
            aep.AuditEvidenceRequest(action="read_adjacent_images", target="img_001"),
            aep.AuditEvidenceRequest(action="read_bid_table", target="1"),
        ],
        mode="pricing",
    )
    assert pr_meta["vision_calls"] == 0
    assert len(pr_res) == 1 and pr_res[0]["action"] == "read_bid_table"


# ---------------------------------------------------------------------------
# 3. Strictly Blind Heterogeneous Vision Routing & Auto-Guards
# ---------------------------------------------------------------------------

def test_blind_field_sanitizer_and_heterogeneous_engine_routing(monkeypatch):
    """Blind sanitizer strips claimed bid values; primary deepseek routes to dashscope_qwen_ocr when ready."""
    sanitized = aep.sanitize_blind_fields(
        ['企业名称究竟是“青岛雅合”还是“青岛雍合”？', "证书编号不一致", "专业：电气系统自动化技术"],
        forbidden_tokens=["青岛雅合", "青岛雍合", "电气系统自动化技术"],
    )
    joined = " ".join(sanitized)
    for forbidden in ("雅合", "雍合", "电气", "还是", "不一致"):
        assert forbidden not in joined
    assert any("企业名称" in f for f in sanitized)

    seen_calls: list[tuple[list[str], str]] = []

    def _fake_vision(sha: str, raw: bytes, fields: list[str], engine: str) -> dict[str, Any]:
        seen_calls.append((fields, engine))
        return {"status": "ok", "cost_cny": 0.001, "result": {"legibility": "clear", "confidence": "high"}}

    monkeypatch.setattr(aep, "dashscope_ocr_status", lambda: {"ok": True, "configured": True})
    out1 = aep.blind_vision_recheck(
        _png_bytes(), ["企业名称", "有效期"], primary_ocr_engine="deepseek", vision_caller=_fake_vision
    )
    assert out1["engine"] == "dashscope_qwen_ocr"

    # When DashScope is unavailable and primary is deepseek -> falls back to zoom-crop mode!
    monkeypatch.setattr(aep, "dashscope_ocr_status", lambda: {"ok": False, "configured": False})
    monkeypatch.setattr("company_bid.platform.semi_finished_runner._credential", lambda: "fake-ds-key")
    out2 = aep.blind_vision_recheck(
        _png_bytes(), ["企业名称"], primary_ocr_engine="deepseek", vision_caller=_fake_vision
    )
    assert out2["engine"] == "deepseek_vision_zoom"


def test_auto_guards_catch_blank_table_hallucination_ocr_conflict_and_tender_next_page_footnote(tmp_path):
    """Auto-guards automatically fetch non-empty tables claimed blank, trigger blind vision on OCR/low-res alarms, and keep page+1 tender footnotes."""
    doc = Document()
    doc.add_heading("初步评审索引表", level=1)
    t1 = doc.add_table(rows=3, cols=2)
    for r, vals in enumerate([["评审因素", "偏离情况"], ["响应文件格式", "完全响应"], ["资格要求", "完全响应"]]):
        for c, v in enumerate(vals):
            t1.rows[r].cells[c].text = v
    view = fba._extract_document_view(doc)

    # Store a 2-page tender txt/virtual doc where page 1 mentions 信用中国 and page 2 has the footnote!
    store = LocalStore(tmp_path / "store")
    tender_criteria = {
        "source_texts": [{
            "filename": "tender.pdf",
            "text": ("2.4 信誉要求：未被人民法院在信用中国网站列入失信被执行人。" + " " * 2960
                     + "（注：(1)(2)(3)项由评审小组登录网站查询，以查询结果为准。）"),
        }]
    }
    corpus = aep.build_audit_evidence_corpus(
        view=view,
        source_format="docx",
        ocr_pages=[
            {
                "candidate_id": "img_012", "order_index": 12, "chapter": "八、安全生产许可证",
                "location": "第12张附图（安全生产许可证）", "image_px": [1754, 1241],
                "bucket": "qualification", "doc_kind": "qualification",
                "redacted_text": "统一社会信用代码：9137020076670639XH 企业名称：青岛雍合科技发展有限公司",
                "redacted_excerpt": "青岛雍合科技发展有限公司",
            },
            {
                "candidate_id": "img_008", "order_index": 8, "chapter": "三、授权委托书",
                "location": "第8张附图（身份证）", "image_px": [415, 268],
                "bucket": "other", "doc_kind": "id_card",
                "redacted_text": "崔志冬", "redacted_excerpt": "崔志冬",
            },
        ],
        proof_image_bytes={"img_012": _png_bytes(1754, 1241), "img_008": _png_bytes(415, 268)},
        tender_criteria=tender_criteria,
        store=store,
        primary_ocr_engine="deepseek",
    )

    vision_targets: list[str] = []

    def _fake_vis(sha: str, raw: bytes, fields: list[str], engine: str) -> dict[str, Any]:
        vision_targets.append(f"{len(raw)}:{engine}")
        return {"status": "ok", "cost_cny": 0.001, "result": {"legibility": "clear", "confidence": "high"}}

    # Specialist emitted ONLY search_tender("信用中国") — forgot read_bid_table & inspect_image_vision!
    results, meta = aep.execute_evidence_requests(
        corpus,
        [aep.AuditEvidenceRequest(action="search_tender", query="信用中国")],
        mode="business",
        findings_for_auto_guards=[
            {"title": "初步评审索引表未填报内容", "location": "初步评审索引表", "detail": "表1为空白"},
            {"title": "安全生产许可证企业名称识别为雍合", "location": "八、安全生产许可证", "detail": "名称差一字"},
            {"title": "检出1张低分辨率嵌入图片", "location": "三、授权委托书", "detail": "尺寸 415×268 像素偏小"},
        ],
        vision_caller=_fake_vis,
    )

    # 1. search_tender kept BOTH page 1 AND page 2 footnote ("由评审小组登录网站查询")!
    st_res = next(r for r in results if r["action"] == "search_tender")
    all_tender_txt = " ".join(p["text"] for p in st_res["result"]["pages"])
    assert "由评审小组登录网站查询" in all_tender_txt
    # 2. Auto-Guard 1 fetched Table 1 cleanly!
    assert "blank_table:T1" in meta["auto_guards"]
    assert any(r["action"] == "read_bid_table" and r["result"]["non_empty_rows"] == 3 for r in results)
    # 3. Auto-Guard 2 triggered blind vision on BOTH img_012 (OCR conflict) and img_008 (415x268)!
    assert "blind_vision:img_012" in meta["auto_guards"]
    assert "blind_vision:img_008" in meta["auto_guards"]
    assert meta["vision_calls"] == 2
    # 4. Auto-Guard 3 attached dominant USCC corroboration!
    uscc_ev = next(r for r in results if r["action"] == "programmatic_entity_corroboration")
    assert uscc_ev["result"]["dominant_uscc"] == "9137020076670639XH"


# ---------------------------------------------------------------------------
# 4. End-to-End 4-Stage Pipeline with Split-Track Arbiters + Local Blocker Demotion
# ---------------------------------------------------------------------------

def test_end_to_end_4stage_arbiters_overturn_false_blockers_dedupe_and_keep_real_defects(tmp_path):
    """Full 4-stage flow:
    - Specialists emit 1-hop evidence_requests
    - Business Arbiter (thinking=enabled, low effort!) dismisses OCR false positive & low-res alarm, merges #10+#21,
      merges e-bid blank-sign warnings into 1 info, preserves real 1-char typo & real blocker
    - Anonymous Pricing Arbiter overturns local deterministic false blockers (LP1, LP2) via absolute enum
      and adds 1-hop BOQ defect (`沟渠破除 9m vs 6m`)
    - `_merge_proof_checks_into_report` removes LP1/LP2, updates check KPIs, and records `arbitration`!
    """
    doc = Document()
    doc.add_heading("六、报价一览表", level=1)
    tp = doc.add_table(rows=3, cols=3)
    for r, vals in enumerate([["序号", "项目名称", "不含税金额（元）"], ["1", "工程费用", "530937.76"], ["合计", "不含税总价", "650937.76"]]):
        for c, v in enumerate(vals):
            tp.rows[r].cells[c].text = v

    doc.add_heading("十五、项目管理机构", level=1)
    doc.add_paragraph(
        "主要人员简历表：王力志，项目经理，高级工程师；朱桂伟，技术负责人，持CP3、CPL3证书，简历执业资格栏填/；"
        "孙善飞，安全负责人，2013年7月毕业于淄博职业学院电气系统自动化技术专业。"
    )
    doc.add_heading("十六、其他材料", level=1)
    doc.add_paragraph(
        "（五）承诺书：青岛雅合科技发展有限公司郑重承诺遵守采购文件及国家管网集团供应商失信行为管理规定相关要求，"
        "本承诺书正文已列出采购人名称与项目名称，但未填写项目编号与标段号。"
    )
    view = fba._extract_document_view(doc)

    store = LocalStore(tmp_path / "store")
    ocr_pages = [
        {
            "candidate_id": "img_012", "order_index": 12, "chapter": "八、安全生产许可证",
            "location": "第12张附图", "image_px": [1754, 1241], "bucket": "qualification",
            "doc_kind": "qualification", "redacted_text": "企业名称：青岛雍合科技发展有限公司 9137020076670639XH",
            "redacted_excerpt": "青岛雍合科技发展有限公司",
        },
        {
            "candidate_id": "img_115", "order_index": 115, "chapter": "十五、项目管理机构",
            "location": "第115张附图（孙善飞毕业证）", "image_px": [1556, 1100], "bucket": "personnel",
            "doc_kind": "personnel_cert", "redacted_text": "孙善飞 电力系统自动化技术 专科 淄博职业学院",
            "redacted_excerpt": "孙善飞 电力系统自动化技术",
        },
    ]

    recorded_requests: list[dict[str, Any]] = []

    def _fake_http(endpoint: str, body: dict[str, Any], secret: str, timeout: int) -> bytes:
        sys_msg = body["messages"][0]["content"]
        n_msgs = len(body["messages"])
        recorded_requests.append({"sys": sys_msg[:60], "thinking": body.get("thinking"), "body": body})
        if "跨专窗终审统筹官" in sys_msg or "业务终审仲裁器" in sys_msg:
            # Verify Cross-Specialist Final Coordinator runs with thinking=enabled & generous output cap
            assert body.get("thinking") == {"type": "enabled"}
            assert int(body.get("max_tokens") or 0) >= 20000
            user_pl = json.loads(body["messages"][1]["content"])
            assert user_pl.get("bid_source_format") == "docx"
            assert "原生原文实锤" in sys_msg
            cands = user_pl["candidate_findings"]
            assert any("basis" in c for c in cands)
            verdicts = []
            keep_tech_id = ""
            keep_sign_id = ""
            for c in cands:
                fid = c["finding_id"]
                t = c["title"]
                if "雍合" in t:
                    verdicts.append({"finding_id": fid, "status": "false_positive_dismissed", "final_severity": "none", "rationale": "异构盲态视觉复核原图为青岛雅合"})
                elif "低分辨率" in t:
                    verdicts.append({"finding_id": fid, "status": "false_positive_dismissed", "final_severity": "none", "rationale": "盲态视觉清晰可读"})
                elif "技术负责人" in t:
                    if not keep_tech_id:
                        keep_tech_id = fid
                        verdicts.append({"finding_id": fid, "status": "confirmed_defect", "final_severity": "warning", "rationale": "保留更完整版本"})
                    else:
                        verdicts.append({"finding_id": fid, "status": "merged_duplicate", "merged_into_id": keep_tech_id, "final_severity": "none", "rationale": "跨模块重复合并"})
                elif "签字" in t:
                    if not keep_sign_id:
                        keep_sign_id = fid
                        verdicts.append({"finding_id": fid, "status": "downgraded_info", "final_severity": "info", "refined_title": "多处签署页签字/盖章状态需电子签章前核对", "rationale": "宪法二合并"})
                    else:
                        verdicts.append({"finding_id": fid, "status": "merged_duplicate", "merged_into_id": keep_sign_id, "final_severity": "none", "rationale": "宪法二合并"})
                elif "承诺书" in t:
                    verdicts.append({"finding_id": fid, "status": "confirmed_defect", "final_severity": "blocker", "rationale": "触发招标否决条件"})
                else:
                    verdicts.append({"finding_id": fid, "status": "confirmed_defect", "final_severity": c["severity"], "rationale": "真实缺陷保留"})
            return _mock_openai_json({
                "verdicts": verdicts,
                "new_findings": [{
                    "check_id": "ai_body_semantics",
                    "severity": "warning",
                    "title": "HSE检查范围出现30处作业点与全文24处矛盾",
                    "location": "施工组织设计·HSE管理体系",
                    "detail": "跨章核实工程概况为24处开挖点。",
                    "suggestion": "统一改为24处。",
                }],
                "summary_note": "已消除2条误报并合并2组重复。",
            })
        if "独立匿名报价终审裁判" in sys_msg:
            return _mock_openai_json({
                "local_verdicts": [
                    {"finding_id": "LP1", "status": "false_positive_dismissed", "final_severity": "none", "rationale": "1.00元系正则误抓条款序号，实为650937.76元"},
                    {"finding_id": "LP2", "status": "false_positive_dismissed", "final_severity": "none", "rationale": "甲供材表0元非投标总报价"},
                ],
                "llm_verdicts": [
                    {"finding_id": "AP1", "status": "confirmed_defect", "final_severity": "warning", "rationale": "荒地错套旱田确凿"},
                ],
                "new_findings": [{
                    "severity": "warning",
                    "dimension": "boq_completeness_and_alignment",
                    "title": "沟渠破除恢复综合单价分析子目数量9m与主清单6m矛盾",
                    "location": "表14综合单价分析表",
                    "detail": "主清单6m，子目错按9m组价。",
                    "suggestion": "按6m重新组价。",
                }],
                "summary_note": "已推翻2条本地正则误报红线，新增1条清单数量矛盾。",
            })
        if "投标文件正文审校专家" in sys_msg or "商务函件、填报与表证" in sys_msg or "技术方案、评分覆盖" in sys_msg:
            return _mock_openai_json({
                "findings": [
                    {
                        "dimension": "form_and_fact_consistency",
                        "severity": "blocker",
                        "basis": "bid",
                        "tender_citations": [],
                        "title": "（五）承诺书未填写项目编号GXCZ-C-26740254",
                        "location": "十六、（五）承诺书",
                        "detail": "招标明示未填项目编号将被否决。",
                    },
                    {
                        "dimension": "form_and_fact_consistency",
                        "severity": "warning",
                        "basis": "bid",
                        "tender_citations": [],
                        "title": "技术负责人简历表执业资格栏空白，与人员汇总表不一致",
                        "location": "十五、2.1技术负责人",
                        "detail": "简历表填/。",
                    },
                    {
                        "dimension": "form_and_fact_consistency",
                        "severity": "warning",
                        "basis": "bid",
                        "tender_citations": [],
                        "title": "承诺书签字处留空",
                        "location": "十六、（五）承诺书",
                        "detail": "未见签字。",
                    },
                ],
                "checked_summary": "完成商务初审",
                "tool_requests": [],
            })
        if "关键人员资格" in sys_msg:
            if n_msgs == 2:
                return _mock_openai_json({
                    "personnel": [],
                    "global_anomalies": [],
                    "tool_requests": [{
                        "action": "inspect_image_vision",
                        "target": "img_115",
                        "neutral_fields": ["毕业学校", "专业"],
                        "reason": "盲态复核毕业证专业",
                    }],
                })
            # Turn 2 after in-specialist blind vision tool executed!
            tool_msg = json.loads(body["messages"][-1]["content"])
            assert tool_msg["tool_results"][0]["result"]["result"]["extracted_fields"]["专业"] == "电力系统自动化技术"
            return _mock_openai_json({
                "personnel": [{
                    "name": "孙善飞",
                    "role": "安全负责人",
                    "matched_certs": [],
                    "anomalies": [{
                        "severity": "warning",
                        "basis": "evidence",
                        "title": "孙善飞毕业证专业与简历表差一字（电力 vs 电气）",
                        "location": "主要人员简历表与毕业证",
                        "detail": "毕业证为电力系统自动化技术，表39填为电气系统自动化技术。",
                    }],
                }],
                "global_anomalies": [{
                    "severity": "warning",
                    "basis": "evidence",
                    "title": "技术负责人简历表执业资格栏填“/”与人员配置表不一致",
                    "location": "表37与表34",
                    "detail": "简历表填/，表34列明CP3/CPL3。",
                }],
                "tool_requests": [],
            })
        if "企业资质" in sys_msg or "证照" in sys_msg:
            if n_msgs == 2:
                return _mock_openai_json({
                    "qualifications": [],
                    "credit_screenshots": [],
                    "missing_required_qualifications": [],
                    "extra_risks": [{
                        "severity": "warning",
                        "title": "安全生产许可证企业名称识别为雍合",
                        "location": "八、安全生产许可证",
                        "detail": "OCR识别为青岛雍合科技发展有限公司",
                    }],
                    "tool_requests": [{
                        "action": "inspect_image_vision",
                        "target": "img_012",
                        "neutral_fields": ["企业名称", "有效期"],
                        "reason": "单字OCR差异复核原图",
                    }],
                })
            # Turn 2: blind vision confirmed original image reads "青岛雅合科技发展有限公司" -> specialist self-dismisses false positive!
            tool_msg = json.loads(body["messages"][-1]["content"])
            assert tool_msg["tool_results"][0]["result"]["result"]["extracted_fields"]["企业名称"] == "青岛雅合科技发展有限公司"
            return _mock_openai_json({
                "qualifications": [],
                "credit_screenshots": [],
                "missing_required_qualifications": [],
                "extra_risks": [],
                "tool_requests": [],
            })
        if "独立匿名报价直审窗口" in sys_msg:
            if n_msgs == 2:
                return _mock_openai_json({
                    "findings": [],
                    "checked_summary": "调表核验中",
                    "tool_requests": [{"action": "read_bid_table", "target": "1", "reason": "核验总汇表"}],
                })
            return _mock_openai_json({
                "findings": [{
                    "dimension": "abnormal_or_template_risk",
                    "severity": "warning",
                    "basis": "bid",
                    "tender_citations": [],
                    "title": "恢复地貌荒地错套旱田定额",
                    "location": "表15",
                    "detail": "荒地套用旱田定额，单价相差10倍。",
                }],
                "checked_summary": "已完成复核",
                "tool_requests": [],
            })
        # Fallback
        return _mock_openai_json({"findings": [], "checked_summary": "ok"})

    def _fake_vision(sha: str, raw: bytes, fields: list[str], engine: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "cost_cny": 0.001,
            "result": {"extracted_fields": {"企业名称": "青岛雅合科技发展有限公司", "专业": "电力系统自动化技术"}, "legibility": "clear", "confidence": "high"},
        }

    base_report = {
        "overall_status": "fail",
        "checks": [
            {"check_id": "pricing_and_arithmetic", "label": "报价与算术", "category": "pricing", "status": "fail", "blocker_count": 1, "warning_count": 1, "info_count": 0, "summary": ""},
            {"check_id": "wps_and_layout", "label": "目录版面", "category": "layout", "status": "warning", "blocker_count": 0, "warning_count": 1, "info_count": 0, "summary": ""},
            {"check_id": "placeholders_and_refs", "label": "占位符", "category": "placeholder", "status": "warning", "blocker_count": 0, "warning_count": 1, "info_count": 0, "summary": ""},
            {"check_id": "archive_personnel_and_certs", "label": "档案", "category": "archive", "status": "skipped", "blocker_count": 0, "warning_count": 0, "info_count": 0, "summary": ""},
        ],
        "findings": [
            {"candidate_id": "LP1", "check_id": "pricing_and_arithmetic", "category": "pricing", "severity": "blocker", "title": "多处不含税总报价不一致（1.00元）", "location": "表1", "detail": "1.00元 vs 650937.76元"},
            {"candidate_id": "LP2", "check_id": "pricing_and_arithmetic", "category": "pricing", "severity": "warning", "title": "检测到零元总报价", "location": "表16", "detail": "0.00元"},
            {"candidate_id": "LB1", "check_id": "wps_and_layout", "category": "layout", "severity": "warning", "title": "检出1张低分辨率嵌入图片", "location": "三、授权委托书", "detail": "415×268 像素偏小"},
            {"candidate_id": "LB2", "check_id": "placeholders_and_refs", "category": "placeholder", "severity": "warning", "title": "多处签字位空白", "location": "报价函", "detail": "未签字"},
        ],
        "pricing": {"within_ceiling": True},
    }
    base_proof_audit = {
        "schema_version": "standalone_proof_audit.v1",
        "ocr": {"status": "completed", "engine": "deepseek", "recognized_count": 2},
        "performance": {"counts": {"total": 0}, "items": []},
        "qualifications": [],
        "credit_screenshots": [],
        "personnel": [],
        "findings": [],
    }

    enhanced = sla.enhance_proof_audit_with_llm(
        base_proof_audit,
        ocr_pages,
        view,
        {"project_name": "测试工程", "disqualification_excerpts": ["承诺书未填项目编号将被否决"]},
        date(2026, 12, 25),
        date(2026, 12, 21),
        store=store,
        source_format="docx",
        project_name="测试工程",
        company_name="青岛雅合科技发展有限公司",
        existing_pricing_findings=[f for f in base_report["findings"] if f["check_id"] == "pricing_and_arithmetic"],
        local_business_findings=[f for f in base_report["findings"] if f["check_id"] in {"wps_and_layout", "placeholders_and_refs"}],
        proof_image_bytes={"img_012": _png_bytes(1754, 1241), "img_115": _png_bytes(1556, 1100)},
        http_caller=_fake_http,
        vision_caller=_fake_vision,
    )

    merged = sba._merge_proof_checks_into_report(base_report, enhanced, source_format="docx")
    titles = [f["title"] for f in merged["findings"]]

    # 1. Local pricing false blockers LP1 & LP2 OVERTURNED!
    assert not any("1.00元" in t or "零元总报价" in t for t in titles)
    # 2. OCR false positive ("雍合") & blurry ID alarm ("低分辨率") DISMISSED!
    assert not any("雍合" in t or "低分辨率" in t for t in titles)
    # 3. Cross-module duplicate on 技术负责人 merged into EXACTLY 1 finding!
    assert sum(1 for t in titles if "技术负责人" in t) == 1
    # 4. E-bid blank signature warnings merged into EXACTLY 1 info!
    sign_items = [f for f in merged["findings"] if "签字" in f["title"]]
    assert len(sign_items) == 1 and sign_items[0]["severity"] == "info"
    # 5. ALL real defects preserved + 1-hop new findings added!
    assert any("承诺书" in f["title"] and f["severity"] == "blocker" for f in merged["findings"])
    assert any("孙善飞毕业证专业" in f["title"] and f["severity"] == "warning" for f in merged["findings"])
    assert any("30处作业点" in f["title"] for f in merged["findings"])
    assert any("荒地错套旱田" in f["title"] for f in merged["findings"])
    assert any("9m与主清单6m" in f["title"] for f in merged["findings"])
    # 6. Check statuses recomputed cleanly (skipped check stays skipped; pricing has 0 blockers!)
    chk_map = {c["check_id"]: c for c in merged["checks"]}
    assert chk_map["pricing_and_arithmetic"]["blocker_count"] == 0
    assert chk_map["pricing_and_arithmetic"]["status"] == "warning"
    assert chk_map["wps_and_layout"]["status"] == "pass"
    assert chk_map["archive_personnel_and_certs"]["status"] == "skipped"
    # Check summary texts were refreshed after arbitration overturned local alerts!
    assert "已排除误报" in chk_map["pricing_and_arithmetic"]["summary"]
    assert "未见阻断或预警" in chk_map["wps_and_layout"]["summary"]
    # Verify Pricing Arbiter ran with thinking=enabled (never disabled for decimal math!)
    pr_arb_reqs = [r for r in recorded_requests if "独立匿名报价终审裁判" in r["sys"]]
    assert len(pr_arb_reqs) == 1
    assert pr_arb_reqs[0]["thinking"] == {"type": "enabled"}
    # 7. Transient keys stripped; transparent `arbitration` audit trail recorded!
    assert "_arbitration_actions" not in enhanced
    assert all("candidate_id" not in f for f in merged["findings"])
    assert len(merged["arbitration"]["local_pricing_overturned"]) == 2
    assert merged["counts"]["blocker"] == 1


def test_blind_vision_recheck_real_dashscope_transport_arg_order_and_cost(monkeypatch):
    """Exercise real `blind_vision_recheck` transport wiring (no vision_caller bypass!) to prevent swapped-arg TypeError."""
    captured: list[tuple[str, str, bytes, float]] = []

    def _strict_transport(endpoint: str, api_key: str, payload_bytes: bytes, timeout: float) -> tuple[int, bytes]:
        assert isinstance(endpoint, str) and endpoint.startswith("https://")
        assert isinstance(api_key, str) and api_key == "sk-test-dashscope"
        assert isinstance(payload_bytes, (bytes, bytearray))
        assert isinstance(timeout, (int, float))
        body = json.loads(payload_bytes.decode("utf-8"))
        # DashScope qwen3.5-ocr image_url must NOT inject unsupported `detail` field
        img_block = body["messages"][0]["content"][0]["image_url"]
        assert "detail" not in img_block
        assert img_block["url"].startswith("data:image/jpeg;base64,")
        prompt_text = body["messages"][0]["content"][-1]["text"]
        assert "压字/弯曲印章" in prompt_text
        captured.append((endpoint, api_key, bytes(payload_bytes), float(timeout)))
        resp = {
            "choices": [{"message": {"content": '{"document_type":"毕业证书","extracted_fields":{"校名":"大连理工大学"},"legibility":"clear","confidence":"high"}'}}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 60},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    monkeypatch.setattr(aep, "dashscope_ocr_status", lambda: {"ok": True, "configured": True})
    monkeypatch.setattr(aep, "resolve_dashscope_api_key", lambda: "sk-test-dashscope")
    monkeypatch.setattr(aep, "_dashscope_default_transport", _strict_transport)

    res = aep.blind_vision_recheck(
        _png_bytes(600, 400),
        ["校名", "证书编号"],
        primary_ocr_engine="deepseek",
    )
    assert res["status"] == "ok"
    assert res["engine"] == "dashscope_qwen_ocr"
    assert res["cost_cny"] > 0
    assert res["result"]["extracted_fields"]["校名"] == "大连理工大学"
    assert len(captured) == 1


def test_postprocess_body_findings_preserves_veto_blocker_even_when_basis_is_template_note():
    """Missing required project code backed by verified tender veto clause must NOT be clamped to info by template_note."""
    sources = {
        "响应人须知前附表15": "须按第六章承诺书格式完善项目编号等信息，未提供或提供的承诺书不符合本条规定的要求，将被否决。",
        "第六章示例": "此表为示例，编制时可参考。",
    }
    parsed = sla.BodySemanticsLLMOutput.model_validate({
        "findings": [
            {
                "dimension": "form_and_fact_consistency",
                "severity": "warning",
                "basis": "template_note",
                "tender_citations": [{"source_id": "响应人须知前附表15", "quote": "未提供或提供的承诺书不符合本条规定的要求，将被否决"}],
                "title": "《承诺书》未见项目编号并保留格式提示",
                "location": "十六、（五）承诺书",
                "detail": "承诺书未见填写项目编号，文末仍保留格式提示。",
            },
            {
                "dimension": "form_and_fact_consistency",
                "severity": "warning",
                "basis": "template_note",
                "tender_citations": [{"source_id": "第六章示例", "quote": "此表为示例"}],
                "title": "保留“此表为示例”提示语",
                "location": "表9",
                "detail": "表尾仍保留招标模板说明语。",
            },
        ],
        "checked_summary": "完成",
    })
    out, _adj, _notes = sla._postprocess_body_findings(
        parsed, sources, tech_scans=[], truncated_targets=[]
    )
    assert len(out) == 2
    assert out[0]["severity"] == "blocker"  # Real verified veto missing required field preserved as blocker!
    assert out[1]["severity"] == "info"     # Pure harmless template note still clamped to info!


def test_auto_guard_precision_no_spurious_table_fetch_and_auto_credit_tender_lookup(tmp_path):
    """Auto-Guard 1 ignores '未见项目编号/未见防腐层修复', while Auto-Guard 3 fetches tender credit clauses automatically."""
    doc = Document()
    doc.add_heading("六、报价一览表", level=1)
    t1 = doc.add_table(rows=3, cols=2)
    for r, vals in enumerate([["项目", "金额"], ["A", "100"], ["合计", "100"]]):
        for c, v in enumerate(vals):
            t1.rows[r].cells[c].text = v
    view = fba._extract_document_view(doc)
    store = LocalStore(tmp_path / "store")
    corpus = aep.build_audit_evidence_corpus(
        view=view,
        source_format="docx",
        tender_criteria={
            "source_texts": [{
                "filename": "tender.pdf",
                "text": "2.4 信誉要求：信用中国失信被执行人由评审小组登录网站查询，以查询结果为准。",
            }]
        },
        store=store,
    )
    results, meta = aep.execute_evidence_requests(
        corpus,
        [],
        mode="business",
        findings_for_auto_guards=[
            {"title": "承诺书未见项目编号", "location": "十六、承诺书", "detail": "未见项目编号"},
            {"title": "未检出招标要求的信用查询截图：信用中国", "location": "信誉章节", "detail": "缺少信用中国"},
        ],
    )
    assert not any(g.startswith("blank_table:") for g in meta["auto_guards"])
    assert "tender_credit_clause" in meta["auto_guards"]
    assert any(
        r["action"] == "search_tender" and "评审小组登录网站查询" in json.dumps(r["result"], ensure_ascii=False)
        for r in results
    )


def test_arbiter_graceful_fallback_preserves_round1_findings(tmp_path):
    """If Arbiter HTTP call fails or returns empty verdicts, Round-1 findings are safely preserved."""
    doc = Document()
    doc.add_heading("十六、其他材料", level=1)
    doc.add_paragraph("承诺书内容测试" * 20)
    view = fba._extract_document_view(doc)
    store = LocalStore(tmp_path / "store")

    def _failing_arbiter_http(endpoint: str, body: dict[str, Any], secret: str, timeout: int) -> bytes:
        sys_msg = body["messages"][0]["content"]
        if "业务终审仲裁器" in sys_msg:
            return _mock_openai_json({"verdicts": [], "new_findings": []})  # empty verdicts -> fallback!
        return _mock_openai_json({
            "findings": [
                {
                    "dimension": "form_and_fact_consistency",
                    "severity": "warning",
                    "basis": "bid",
                    "tender_citations": [],
                    "title": "保留的一轮真实发现",
                    "location": "十六、其他材料",
                    "detail": "详情",
                },
                {
                    "dimension": "form_and_fact_consistency",
                    "severity": "info",
                    "basis": "bid",
                    "tender_citations": [],
                    "title": "第二条一轮发现触发仲裁器",
                    "location": "十六、其他材料",
                    "detail": "详情2",
                },
            ],
            "checked_summary": "完成",
        })

    enhanced = sla.enhance_proof_audit_with_llm(
        {"ocr": {"status": "no_images"}, "performance": {"counts": {"total": 0}, "items": []}, "findings": []},
        [],
        view,
        {},
        date(2026, 12, 25),
        None,
        store=store,
        source_format="docx",
        strict_pricing_redaction=True,
        http_caller=_failing_arbiter_http,
    )
    assert enhanced["llm_audit"]["business_arbiter"]["status"] == "fallback"
    assert any("保留的一轮真实发现" in f["title"] for f in enhanced["findings"])


# ---------------------------------------------------------------------------
# 5. Foundational Parser Bugfix Regressions (Kept from Low-Level Fixes)
# ---------------------------------------------------------------------------

def test_parser_bugfix_merged_cells_date_blanks_and_tax_label_and_clause_index():
    """Verify low-level parser bugfixes: merged cell dedupe, BOQ footer downgrade, 不含税金额!=税金, clause `1.` not 1.00元."""
    assert fba._is_tax_amount_label("不含税金额") is False
    assert fba._is_tax_amount_label("含税金额") is False
    assert fba._is_tax_amount_label("增值税") is True
    assert fba._is_tax_amount_label("销项税额") is True

    doc = Document()
    doc.add_heading("六、报价一览表", level=1)
    # Table 1: prose notes with clause `1.本清单为不含税...`
    t_notes = doc.add_table(rows=2, cols=1)
    t_notes.rows[0].cells[0].text = "工程量清单编制说明"
    t_notes.rows[1].cells[0].text = "1.本清单为不含税全费用综合单价清单。"
    # Table 2: grand total summary
    t_sum = doc.add_table(rows=4, cols=3)
    for r, vals in enumerate([
        ["表一:工程造价汇总表", "表一:工程造价汇总表", "表一:工程造价汇总表"],
        ["序号", "项目名称", "金额（元）"],
        ["三", "不含税金额", "650937.76"],
        ["五", "含税金额", "709522.16"],
    ]):
        for c, v in enumerate(vals):
            t_sum.rows[r].cells[c].text = v
    # Table 3: BOQ footer with merged blank date cells (must count as 1, NOT 6, and info NOT warning!)
    t_boq = doc.add_table(rows=2, cols=6)
    t_boq.rows[0].cells[0].text = "项目编码"
    t_boq.rows[1].cells[0].merge(t_boq.rows[1].cells[5])
    t_boq.rows[1].cells[0].text = "编制人：          年    月    日     审核人：          年    月    日"

    view = fba._extract_document_view(doc)
    ctx = fba.AuditContext(doc=doc, view=view, raw_bytes=b"", filename="bid.docx", source_format="docx")
    report = fba.evaluate_final_bid(ctx)

    # Zero pricing blockers (clause `1.` NOT parsed as 1.00元!)
    pr_blockers = [f for f in report["findings"] if f["check_id"] == "pricing_and_arithmetic" and f["severity"] == "blocker"]
    assert pr_blockers == []
    assert Decimal(str(report["pricing"]["canonical_total_yuan"])) == Decimal("650937.76")
    # BOQ footer date blanks counted accurately (1 unique merged cell, NOT 6 copies) and downgraded to info!
    date_f = [f for f in report["findings"] if "日期" in f["title"] and ("空槽" in f["title"] or "日期槽" in f["title"])]
    assert len(date_f) == 1
    assert date_f[0]["severity"] == "info"
    assert "1 处" in date_f[0]["title"]


# ---------------------------------------------------------------------------
# 6. Anti-Patch Hygiene & Generalization Regressions
# ---------------------------------------------------------------------------

def test_no_sample_specific_hardcoding_in_audit_modules():
    """Ensure P0/P1 sample-specific prompts, lookup tables, and historical names stay out of production audit modules."""
    root = Path(__file__).resolve().parents[1] / "src" / "company_bid" / "platform"
    audit_files = (
        "standalone_llm_auditor.py",
        "standalone_bid_audit.py",
        "audit_evidence_pipeline.py",
        "bid_proof_auditor.py",
        "final_bid_audit.py",
    )
    forbidden = (
        "青岛雅合",
        "山东东信",
        "王红军",
        "郑亮",
        "吴宗祥",
        "谢超",
        "朱桂伟",
        "长郴线",
        "潜湘线",
        "CP4",
        "令一个",
        "经典问题手册",
        "临时用地赔偿费",
        "荒地错套旱田",
        "_HANDWRITING_CONFUSABLE_GROUPS",
        "_pricing_finding_overlaps_local",
    )
    for fname in audit_files:
        text = (root / fname).read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Sample-specific token {token!r} leaked into {fname}"


def test_auto_guard_credit_site_triggers_for_any_credit_website():
    """Auto-Guard 3 must search tender credit clauses for ANY missing credit website, not only '信用中国'."""
    corpus = aep.build_audit_evidence_corpus(
        view=None,
        source_format="docx",
        ocr_pages=[],
        tender_criteria={
            "_per_file_texts": [
                (
                    "tender.pdf",
                    "main",
                    "[招标第10页]\n信誉要求：中国政府采购网及国家企业信用信息公示系统记录由评审小组现场查询核验。",
                )
            ]
        },
    )
    for site in ("国家企业信用信息公示系统", "中国政府采购网"):
        ev, meta = aep.execute_evidence_requests(
            corpus,
            [],
            mode="business",
            findings_for_auto_guards=[
                {
                    "title": f"未检出招标要求的信用查询截图：{site}",
                    "detail": f"招标要求提供 {site} 查询记录。",
                }
            ],
        )
        assert "tender_credit_clause" in meta["auto_guards"]
        assert any(e["action"] == "search_tender" and site in e["target"] for e in ev)


def test_anonymous_pricing_llm_preserves_findings_when_local_rule_shares_keyword(tmp_path):
    """Anonymous pricing LLM must NOT swallow its findings on keyword overlap before Pricing Arbiter sees them."""
    store = LocalStore(tmp_path)
    doc = Document()
    doc.add_heading("报价一览表", level=1)
    tbl = doc.add_table(rows=2, cols=3)
    for c, v in enumerate(["项目名称", "不含税总价", "含税总价"]):
        tbl.rows[0].cells[c].text = v
    for c, v in enumerate(["测试项目", "100000.00", "109000.00"]):
        tbl.rows[1].cells[c].text = v
    view = fba._extract_document_view(doc)

    def _fake_http(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        return _mock_openai_json({
            "findings": [
                {
                    "dimension": "tax_and_required_components",
                    "severity": "warning",
                    "basis": "bid",
                    "tender_citations": [],
                    "title": "未单独列明增值税税额行",
                    "location": "表1",
                    "detail": "报价表列出了不含税价与含税价，未单列增值税税额。",
                    "snippet": "不含税总价 100000.00",
                    "suggestion": "补充增值税税额栏。",
                }
            ],
            "checked_summary": "已核对",
        })

    findings, _meta = sla.audit_pricing_anonymous_llm(
        view,
        "docx",
        {},
        existing_pricing_findings=[
            {
                "check_id": "pricing_and_arithmetic",
                "severity": "blocker",
                "title": "未单列增值税税额（可能为本地误报）",
                "detail": "本地正则未检出单列增值税税额。",
            }
        ],
        store=store,
        http_caller=_fake_http,
    )
    assert len(findings) == 1
    assert "增值税税额" in findings[0]["title"]


def test_auto_guard_2_precision_targeting_canonical_dedupe_and_exact_pixel_priority():
    """Auto-Guard 2 must:
    1. Resolve explicit '第19张附图' (not leading chapter '1') and canonical-dedupe duplicate specialist vision requests.
    2. Prioritize exact pixel-dimension low-res matches (e.g. 415x268 -> img_004) over fuzzy chapter fallbacks.
    3. Never steal vision quota by grabbing chapter index 0 (e.g. img_005) when a specialist already queued img_007
       in that chapter; and when Pass B fallback IS needed, select highest excerpt overlap rather than index 0.
    """
    ocr_pages = [
        {
            "candidate_id": "img_004", "order_index": 4, "chapter": "三、授权委托书",
            "location": "三、授权委托书（第4张图）", "image_px": [415, 268],
            "bucket": "personnel", "doc_kind": "id_card",
            "redacted_text": "居民身份证 委托代理人", "redacted_excerpt": "居民身份证 委托代理人",
        },
        {
            "candidate_id": "img_005", "order_index": 5, "chapter": "八、营业执照与资质证书",
            "location": "八、营业执照与资质证书 · 第5张附图", "image_px": [1675, 1185],
            "bucket": "qualification", "doc_kind": "qualification",
            "redacted_text": "营业执照 统一社会信用代码", "redacted_excerpt": "营业执照 统一社会信用代码",
        },
        {
            "candidate_id": "img_007", "order_index": 7, "chapter": "八、营业执照与资质证书",
            "location": "八、营业执照与资质证书 · 第7张附图", "image_px": [1754, 1241],
            "bucket": "qualification", "doc_kind": "qualification",
            "redacted_text": "安全生产许可证 某测试公司", "redacted_excerpt": "安全生产许可证 某测试公司",
        },
        {
            "candidate_id": "img_019", "order_index": 19, "chapter": "1.财务报告",
            "location": "1.财务报告 · 第19张附图", "image_px": [1345, 1901],
            "bucket": "qualification", "doc_kind": "qualification",
            "redacted_text": "审计报告签字页 注册会计师", "redacted_excerpt": "审计报告签字页 注册会计师",
        },
        {
            "candidate_id": "img_091", "order_index": 91, "chapter": "2.项目经理资料",
            "location": "2.项目经理资料 · 第91张附图", "image_px": [598, 381],
            "bucket": "personnel", "doc_kind": "id_card",
            "redacted_text": "居民身份证", "redacted_excerpt": "居民身份证",
        },
        {
            "candidate_id": "img_093", "order_index": 93, "chapter": "2.项目经理资料",
            "location": "2.项目经理资料 · 第93张附图", "image_px": [1424, 961],
            "bucket": "personnel", "doc_kind": "personnel_cert",
            "redacted_text": "普通高等学校毕业证书 计算机网络技术专业", "redacted_excerpt": "普通高等学校毕业证书 计算机网络技术专业",
        },
    ]
    img_bytes = {p["candidate_id"]: _png_bytes(p["image_px"][0], p["image_px"][1]) for p in ocr_pages}
    corpus = aep.build_audit_evidence_corpus(
        view=None,
        source_format="docx",
        ocr_pages=ocr_pages,
        proof_image_bytes=img_bytes,
        primary_ocr_engine="deepseek",
    )

    # 1. Explicit "第19张附图" resolves to img_019, NOT chapter prefix "1"!
    im19, _ = corpus.resolve_image_record("1.财务报告 第19张附图（审计报告签字页）")
    assert im19 is not None and im19["candidate_id"] == "img_019"

    seen_calls: list[tuple[str, list[str]]] = []

    def _fake_vis(sha: str, raw: bytes, fields: list[str], engine: str) -> dict[str, Any]:
        cid = next(k for k, v in img_bytes.items() if v == raw)
        seen_calls.append((cid, list(fields)))
        return {"status": "ok", "cost_cny": 0.001, "result": {"legibility": "clear", "confidence": "high"}}

    # Specialists request img_007 TWICE (by ID and by descriptive text) and img_019 by text,
    # while forgetting img_004 (415x268 low-res) and img_093 (graduation cert in chapter with img_091 first!).
    _ev, meta = aep.execute_evidence_requests(
        corpus,
        [
            aep.AuditEvidenceRequest(
                action="inspect_image_vision",
                target="img_007",
                neutral_fields=["企业名称", "有效期"],
                reason="名称不一致",
            ),
            aep.AuditEvidenceRequest(
                action="inspect_image_vision",
                target="安全生产许可证扫描件（八、营业执照与资质证书第7张附图）",
                neutral_fields=["企业名称", "证号"],
                reason="名称不一致",
            ),
            aep.AuditEvidenceRequest(
                action="inspect_image_vision",
                target="1.财务报告 第19张附图",
                neutral_fields=["注册会计师签名"],
                reason="签名冲突",
            ),
        ],
        mode="business",
        findings_for_auto_guards=[
            {"title": "安全生产许可证企业名称识别异常", "location": "八、营业执照与资质证书", "detail": "名称差一字"},
            {"title": "项目经理毕业证书校名与简历表不一致", "location": "2.项目经理资料", "detail": "毕业证书专业计算机网络技术校名冲突"},
            {"title": "检出1张低分辨率嵌入图片", "location": "三、授权委托书", "detail": "尺寸偏小(415×268像素)"},
        ],
        vision_caller=_fake_vis,
    )

    called_ids = [cid for cid, _ in seen_calls]
    # img_007 deduplicated to EXACTLY 1 call (merging neutral_fields)!
    assert called_ids.count("img_007") == 1
    img7_fields = next(fs for cid, fs in seen_calls if cid == "img_007")
    assert "有效期" in img7_fields and "证号" in img7_fields
    # img_005 (license at index 0 of chapter 8) MUST NOT be grabbed since img_007 is already queued!
    assert "img_005" not in called_ids
    # img_004 (exact pixel match 415x268) MUST be queued & inspected!
    assert "blind_vision:img_004" in meta["auto_guards"]
    assert "img_004" in called_ids
    # Pass B for chapter 2 MUST score excerpt overlap and pick img_093 (diploma), NOT img_091 (ID card at index 0)!
    assert "blind_vision:img_093" in meta["auto_guards"]
    assert "img_093" in called_ids
    assert "img_091" not in called_ids
    # img_019 resolved accurately!
    assert "img_019" in called_ids
    assert meta["vision_calls"] == 4


def test_pricing_arbiter_verifies_llm_math_without_local_conflicts_and_humanizes_arbiter_ids(tmp_path):
    """Verify the 4 blind-test fixes:
    1. Pricing Arbiter runs whenever `llm_pricing_findings` is non-empty (even with 0 local conflicts / 0 1-hop reqs)
       and applies `refined_detail` + `refined_suggestion`.
    2. `humanize_user_finding_text` strips leaked internal Arbiter IDs (`F26`, `AP1`, `LP1`) while preserving real codes.
    3. `placeholders_and_refs` check summary refreshes when local placeholder alerts are merged by Business Arbiter.
    4. `_run_body_single_window` enforces cross-track pricing-chapter ownership only when `exclude_pricing_tables=True`.
    """
    store = LocalStore(tmp_path)
    seen_payloads: list[dict[str, Any]] = []

    def _fake_call_llm(**kwargs):
        seen_payloads.append(kwargs["payload"])
        return (
            aep.PricingArbiterOutput(
                llm_verdicts=[
                    aep.PricingFindingVerdict(
                        finding_id="AP1",
                        status="confirmed_defect",
                        final_severity="info",
                        refined_detail="不含税394900.00元、含税418594.00元、税率6%，精确税额为23694.00元。",
                        refined_suggestion="在报价表增设增值税税额栏并填写23694.00元（大写贰万叁仟陆佰玖拾肆元整）。",
                        rationale="更正一轮心算偏差23700->23694",
                    )
                ],
                summary_note="已复核税额算术。",
            ),
            {"status": "completed", "cost_cny": 0.03},
        )

    final_pr, _local_act, pr_meta = aep.run_pricing_arbiter(
        local_pricing_findings=[],
        llm_pricing_findings=[
            {
                "check_id": "pricing_and_arithmetic",
                "category": "pricing",
                "source": "anonymous_pricing_llm",
                "severity": "info",
                "title": "报价表未单独列明增值税税额",
                "location": "3 报价表",
                "detail": "税额应为23700.00元。",
                "snippet": "不含税 394900.00; 含税 418594.00; 税率6%",
                "suggestion": "填写23700.00元。",
            }
        ],
        fetched_evidence=[],
        anonymize_value=lambda v: v,
        verify_no_identity_leaked=lambda _p: None,
        restore_display_text=lambda s: s,
        call_llm=_fake_call_llm,
        store=store,
    )
    assert pr_meta["status"] == "completed"
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["llm_pricing_candidates"][0]["snippet"].startswith("不含税")
    assert "23694.00" in final_pr[0]["detail"]
    assert "23694.00" in final_pr[0]["suggestion"]

    # 2. Internal arbiter candidate IDs stripped cleanly without harming real certificate/standard codes
    assert sla.humanize_user_finding_text("请填写项目经理姓名，并与F26合并处理。") == "请填写项目经理姓名。"
    assert sla.humanize_user_finding_text("多处签署栏空白（已合并至F17）。") == "多处签署栏空白。"
    assert sla.humanize_user_finding_text("证号B34230430071、GB/T 21246、CP3证书齐全。") == "证号B34230430071、GB/T 21246、CP3证书齐全。"

    # 3. `placeholders_and_refs` summary refreshes when LB1 is merged by Business Arbiter
    base_rep = {
        "overall_status": "warning",
        "checks": [
            {
                "check_id": "placeholders_and_refs",
                "label": "占位符",
                "category": "placeholders",
                "status": "warning",
                "blocker_count": 0,
                "warning_count": 1,
                "info_count": 0,
                "summary": "检出 0 处硬性占位/域错、1 处人名空槽",
            }
        ],
        "findings": [
            {
                "candidate_id": "LB1",
                "check_id": "placeholders_and_refs",
                "severity": "warning",
                "title": "承诺条款中拟任项目经理/负责人姓名留空",
                "location": "11 承诺函",
                "detail": "姓名留空",
            }
        ],
        "pricing": {"within_ceiling": True},
    }
    merged = sba._merge_proof_checks_into_report(
        base_rep,
        {
            "ocr": {"status": "completed", "message": "完成"},
            "performance": {"counts": {"total": 0}},
            "qualifications": [],
            "credit_screenshots": [],
            "personnel": [],
            "findings": [
                {
                    "check_id": "ai_body_semantics",
                    "severity": "warning",
                    "title": "承诺函项目经理姓名留空",
                    "location": "11 承诺函",
                    "detail": "项目经理姓名空槽未填。",
                }
            ],
            "_arbitration_actions": {
                "local_business_actions": {"LB1": {"status": "false_positive_dismissed", "orig_title": "人名留空"}}
            },
            "llm_audit": {"status": "completed", "modules": {"body_semantics": {"status": "completed", "finding_count": 1}}},
        },
        source_format="docx",
    )
    ph_chk = next(c for c in merged["checks"] if c["check_id"] == "placeholders_and_refs")
    assert ph_chk["status"] == "pass"
    assert "1 处人名空槽" not in ph_chk["summary"]
    assert "已复核合并" in ph_chk["summary"]

    # 4. Cross-track pricing-chapter dedupe rule injected ONLY when exclude_pricing_tables=True
    doc = Document()
    doc.add_heading("1 投标函", level=1)
    doc.add_paragraph("投标人承诺完全响应采购文件要求。")
    view = fba._extract_document_view(doc)
    captured_sys: list[str] = []

    def _cap_http(_ep, body, _sec, _to):
        captured_sys.append(body["messages"][0]["content"])
        return _mock_openai_json({"findings": [], "checked_summary": "ok"})

    for excl in (True, False):
        sla._run_body_single_window(
            operation="body_commercial",
            window_role="commercial",
            view=view,
            source_format="docx",
            tender_criteria={},
            project_name="测试项目",
            company_name="测试公司",
            ref_date=date(2026, 6, 1),
            pricing_meta=None,
            pdf_page_map=None,
            company_scans=[],
            tech_scans=[],
            redactor=sla.SensitivePseudonymizer(),
            allowed_chapters=None,
            exclude_table_indices=None,
            exclude_pricing_tables=excl,
            cross_module_facts={},
            cross_domain_commitments=None,
            store=store,
            db=None,
            http_caller=_cap_http,
        )
    assert "报价章节跨轨防重边界" in captured_sys[0]
    assert "报价章节跨轨防重边界" not in captured_sys[1]


def test_blind_vision_recheck_auto_zooms_wide_desktop_web_screenshot(monkeypatch):
    """Wide landscape web screenshots (e.g. 1386x780) automatically get a 2x zoomed central composite in single image block for DashScope."""
    import base64

    captured_dims: list[tuple[int, int]] = []
    captured_prompts: list[str] = []

    def _transport(_ep: str, _key: str, payload_bytes: bytes, _to: float) -> tuple[int, bytes]:
        body = json.loads(payload_bytes.decode("utf-8"))
        blocks = body["messages"][0]["content"]
        # DashScope path MUST stay single image_url block (no multi-image rejection)
        img_blocks = [b for b in blocks if b.get("type") == "image_url"]
        assert len(img_blocks) == 1
        data_url = img_blocks[0]["image_url"]["url"]
        raw_jpeg = base64.b64decode(data_url.split(",", 1)[1])
        with Image.open(BytesIO(raw_jpeg)) as sent_im:
            captured_dims.append(sent_im.size)
        captured_prompts.append(blocks[-1]["text"])
        resp = {
            "choices": [{"message": {"content": '{"document_type":"信用网页截图","extracted_fields":{"住所":"某市某区某路11号"},"legibility":"clear","confidence":"high"}'}}],
            "usage": {"prompt_tokens": 1400, "completion_tokens": 60},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    monkeypatch.setattr(aep, "dashscope_ocr_status", lambda: {"ok": True, "configured": True})
    monkeypatch.setattr(aep, "resolve_dashscope_api_key", lambda: "sk-test-dashscope")
    monkeypatch.setattr(aep, "_dashscope_default_transport", _transport)

    res = aep.blind_vision_recheck(
        _png_bytes(1386, 780),
        ["住所"],
        primary_ocr_engine="deepseek",
    )
    assert res["status"] == "ok"
    assert len(captured_dims) == 1
    sent_w, sent_h = captured_dims[0]
    # Vertical composite stacks full screenshot + 2x center crop -> taller than original 780px!
    assert sent_h > 1100 and sent_w >= 1386
    assert "2 倍高清放大特写" in captured_prompts[0]


def test_pricing_table_xml_merge_dedupe_and_internal_review_docx_excluded():
    """Verify:
    1. `_serialize_pricing_table_anonymized` collapses XML horizontal merges (e.g. merged `合计总价`) while keeping distinct adjacent `12 | 12`.
    2. `_pack_anonymous_pricing_tender` excludes non-main internal review `.docx` attachments (`投标文件审核表`).
    """
    doc = Document()
    doc.add_heading("4 分项报价明细表", level=1)
    tbl = doc.add_table(rows=3, cols=4)
    for c, v in enumerate(["序号", "内容", "不含税报价(万元)", "备注"]):
        tbl.rows[0].cells[c].text = v
    for c, v in enumerate(["1", "检测项", "12", "12"]):
        tbl.rows[1].cells[c].text = v
    tbl.rows[2].cells[0].merge(tbl.rows[2].cells[1])
    tbl.rows[2].cells[0].text = "合计总价"
    tbl.rows[2].cells[2].text = "39.49"
    tbl.rows[2].cells[3].text = "税率6%"

    view = fba._extract_document_view(doc)
    empty_terms = {"bidder_names": [], "bidder_stems": [], "purchaser_names": [], "project_names": [], "tender_codes": [], "person_names": []}
    ser = sla._serialize_pricing_table_anonymized(view.tables[0], "docx", empty_terms)
    assert ser is not None
    # Row 2 keeps distinct adjacent `12 | 12`!
    assert ser["rows"][1] == ["1", "检测项", "12", "12"]
    # Row 3 collapses XML merged `合计总价` to ONE cell (not `['合计总价', '合计总价', ...]`)!
    assert ser["rows"][2] == ["合计总价", "39.49", "税率6%"]

    # Non-main files semantically classified in `file_roles` as `non_tender_internal` or `suspected_unrelated`
    # must be excluded from pricing tender sources without brittle keyword blacklists!
    sources, _trunc = sla._pack_anonymous_pricing_tender(
        {
            "file_roles": [
                {"filename": "招标主件.pdf", "role": "tender_main", "reason": "正式招标主文件"},
                {"filename": "通用审核表.docx", "role": "non_tender_internal", "reason": "内部审核表"},
                {"filename": "其他项目清单.pdf", "role": "suspected_unrelated", "reason": "非本项目文件"},
            ],
            "_per_file_texts": [
                ("招标主件.pdf", "main", "[招标第10页]\n最高投标限价45万元（不含税），须列明不含税价和增值税税额。"),
                ("通用审核表.docx", "attachment", "投标文件审核表\n项目限价：45万元（含税不含税） | 项目预算金额：39.49万元"),
                ("其他项目清单.pdf", "attachment", "其他项目最高限价999万元"),
            ],
        },
        empty_terms,
    )
    joined = "\n".join(sources.values())
    assert "最高投标限价45万元" in joined
    assert "投标文件审核表" not in joined
    assert "含税不含税" not in joined
    assert "其他项目最高限价" not in joined


def test_deadline_extraction_skips_distribution_window_and_uses_open_time_plus_date_summary_refresh():
    """Verify:
    1. `_extract_deadline_parts` ignores tender-file distribution end dates (`询比文件发放时间至...`) and captures `开启时间`.
    2. Explicit submission deadline overrides `开启时间`.
    3. `dates_and_deadline` check summary refreshes cleanly when local date alerts are merged by Coordinator.
    """
    from company_bid.platform import bid_proof_auditor as bpa

    inquiry_txt = (
        "四、时间安排\n"
        "1、询比文件发放时间：2026年4月15日11:00:00至 2026年4月28日11:00:00（北京时间）。\n"
        "2、询比文件发放方式：电子平台\n"
        "3、响应文件开启时间：2026年4月29日8:30（北京时间）\n"
    )
    dt, tm = bpa._extract_deadline_parts(inquiry_txt)
    assert dt == date(2026, 4, 29)
    assert tm == "08:30"

    explicit_txt = (
        "1、响应文件开启时间：2026年5月10日9:00\n"
        "2、响应文件递交截止时间：2026年5月8日14:30\n"
    )
    dt2, tm2 = bpa._extract_deadline_parts(explicit_txt)
    assert dt2 == date(2026, 5, 8)
    assert tm2 == "14:30"

    base_rep = {
        "overall_status": "fail",
        "checks": [
            {
                "check_id": "dates_and_deadline",
                "label": "日期",
                "category": "dates",
                "status": "fail",
                "blocker_count": 2,
                "warning_count": 0,
                "info_count": 0,
                "summary": "检出 2 项日期逻辑异常",
            }
        ],
        "findings": [
            {"candidate_id": "LB2", "check_id": "dates_and_deadline", "severity": "blocker", "title": "封面落款日期晚于开标截止时间", "location": "封面", "detail": "落款日期异常"},
            {"candidate_id": "LB3", "check_id": "dates_and_deadline", "severity": "blocker", "title": "承诺落款日期晚于开标截止时间", "location": "承诺函", "detail": "落款日期异常"},
        ],
        "pricing": {"within_ceiling": True},
    }
    merged = sba._merge_proof_checks_into_report(
        base_rep,
        {
            "ocr": {"status": "completed", "message": "完成"},
            "performance": {"counts": {"total": 0}},
            "qualifications": [],
            "credit_screenshots": [],
            "personnel": [],
            "findings": [],
            "_arbitration_actions": {
                "local_business_actions": {
                    "LB2": {"status": "false_positive_dismissed", "orig_title": "封面日期"},
                    "LB3": {"status": "false_positive_dismissed", "orig_title": "承诺日期"},
                }
            },
            "llm_audit": {"status": "completed", "modules": {}},
        },
        source_format="docx",
    )
    dt_chk = next(c for c in merged["checks"] if c["check_id"] == "dates_and_deadline")
    assert dt_chk["status"] == "pass"
    assert "2 项日期逻辑异常" not in dt_chk["summary"]
    assert "已复核合并" in dt_chk["summary"]
