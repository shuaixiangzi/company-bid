"""Tests for on-demand AI semantic deep review on final bid audits (DOCX & PDF)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas as rl_canvas

from company_bid.platform import final_bid_ai_review as ai_mod
from company_bid.platform import final_bid_audit as fba
from company_bid.platform.final_bid_audit_api import install_final_bid_audit_routes
from company_bid.storage import LocalStore


def _make_docx_bytes(paragraphs: list[tuple[str, str]], tables: list[list[list[str]]] | None = None) -> bytes:
    doc = Document()
    for style, text in paragraphs:
        if style:
            doc.add_heading(text, level=1)
        else:
            doc.add_paragraph(text)
    for rows in tables or []:
        tbl = doc.add_table(rows=len(rows), cols=len(rows[0]))
        for r_i, row in enumerate(rows):
            for c_i, val in enumerate(row):
                tbl.rows[r_i].cells[c_i].text = val
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_scanned_only_pdf() -> bytes:
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    img = Image.new("RGB", (900, 1200), (242, 240, 236))
    ibuf = BytesIO()
    img.save(ibuf, format="PNG")
    ibuf.seek(0)
    for _ in range(3):
        c.drawImage(ImageReader(ibuf), 40, 40, width=515, height=740)
        c.showPage()
    c.save()
    return buf.getvalue()


def _make_text_pdf(lines: list[str]) -> bytes:
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    c.setFont("STSong-Light", 11)
    y = 790
    for ln in lines:
        c.drawString(56, y, ln)
        y -= 20
    c.showPage()
    c.save()
    return buf.getvalue()


class _FakeConn:
    def __init__(self, state: dict):
        self.state = state

    def execute(self, sql: str, params=()):
        q = " ".join(sql.split())
        if "SELECT to_regclass" in q:
            return SimpleNamespace(fetchone=lambda: {"ok": False}, fetchall=lambda: [])
        if "FROM company_profile" in q:
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        if "FROM run_results" in q:
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
        if "FROM project_inputs" in q:
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: list(self.state.get("tender_inputs", [])))
        if "SELECT * FROM project_final_audits WHERE project_id = %s AND audit_id = %s" in q:
            pid, aid = params
            row = self.state["rows"].get(aid)
            found = dict(row) if (row and row["project_id"] == pid) else None
            return SimpleNamespace(fetchone=lambda: found, fetchall=lambda: [found] if found else [])
        if "UPDATE project_final_audits SET ai_review_json" in q:
            raw_json, pid, aid = params
            row = self.state["rows"].get(aid)
            if not row or row["project_id"] != pid:
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])
            row["ai_review_json"] = json.loads(raw_json)
            return SimpleNamespace(fetchone=lambda: dict(row), fetchall=lambda: [dict(row)])
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])


class _FakeDb:
    def __init__(self, state: dict):
        self.state = state
        self.audits: list[dict] = []

    @contextmanager
    def _transaction(self):
        yield _FakeConn(self.state)

    def _project(self, _conn, actor_id, project_id, *, write=False):
        proj = self.state["project"]
        if proj["project_id"] != project_id:
            raise fba.NotFound("project missing")
        if write and proj["owner_user_id"] != actor_id:
            raise fba.NotFound("not owner")
        return proj

    def _actor(self, _conn, actor_id, *, lock=False):
        return {"user_id": actor_id, "username": "bidder01", "role": "member"}

    def _audit(self, _conn, action, *, actor_id=None, project_id=None, run_id=None, token=None, provenance=None):
        self.audits.append(
            {
                "action": action,
                "actor_id": actor_id,
                "project_id": project_id,
                "run_id": run_id,
                "provenance": provenance,
            }
        )


def _mock_deepseek_ok_response(model_payload: dict) -> bytes:
    body = {
        "id": "chatcmpl-test-ai-review",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": json.dumps(model_payload, ensure_ascii=False),
                },
            }
        ],
        "usage": {
            "prompt_tokens": 4200,
            "prompt_cache_hit_tokens": 1200,
            "prompt_cache_miss_tokens": 3000,
            "completion_tokens": 680,
            "total_tokens": 4880,
        },
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def _seed_audit(tmp_path: Path, *, filename: str, raw_bytes: bytes, tender_docx_bytes: bytes | None = None):
    store = LocalStore(tmp_path / "store")
    project_id = "a" * 32
    audit_id = "b" * 32
    owner_id = "1" * 32
    ext = "pdf" if filename.lower().endswith(".pdf") else "docx"
    src_key = f"projects/{project_id}/final-audits/{audit_id}/source.{ext}"
    fba._store_immutable_bytes(store, src_key, raw_bytes)

    tender_inputs = []
    if tender_docx_bytes is not None:
        t_key = f"projects/{project_id}/inputs/tender.docx"
        fba._store_immutable_bytes(store, t_key, tender_docx_bytes)
        tender_inputs.append({"path": t_key, "media_type": fba.DOCX_MEDIA_TYPE})

    row = {
        "audit_id": audit_id,
        "project_id": project_id,
        "owner_user_id": owner_id,
        "source_run_id": None,
        "version_no": 1,
        "uploaded_by": owner_id,
        "original_filename": filename,
        "source_storage_key": src_key,
        "source_sha256": "0" * 64,
        "source_size_bytes": len(raw_bytes),
        "refreshed_docx_key": None,
        "refreshed_docx_bytes": None,
        "refreshed_pdf_key": None,
        "refreshed_pdf_bytes": None,
        "wps_status": "skipped",
        "wps_error_reason": None,
        "page_count": 1,
        "toc_entry_count": 0,
        "overall_status": "pass",
        "blocker_count": 0,
        "warning_count": 0,
        "info_count": 0,
        "ceiling_wan": None,
        "bid_deadline_date": None,
        "notes": "",
        "report_json": {
            "context": {
                "project_name": "2026年东部成品油管道外腐蚀检测服务",
                "company_name": "青岛雅合科技发展有限公司",
                "tender_code": "ZB-2026-088",
                "ceiling_wan": 150.0,
                "bid_deadline": "2026-12-30",
            },
            "findings": [],
        },
        "diff_summary_json": {},
        "ai_review_json": None,
        "created_at": datetime.now(timezone.utc),
    }
    state = {
        "project": {
            "project_id": project_id,
            "name": "2026年东部成品油管道外腐蚀检测服务",
            "owner_user_id": owner_id,
        },
        "rows": {audit_id: row},
        "tender_inputs": tender_inputs,
    }
    db = _FakeDb(state)
    library = SimpleNamespace(store=store, db=db, temporary_root=tmp_path / "tmp", max_upload_bytes=20 * 1024 * 1024)
    return db, library, store, owner_id, project_id, audit_id


def test_ai_semantic_deep_review_docx_end_to_end_caching_and_captures(tmp_path: Path):
    bid_bytes = _make_docx_bytes(
        [
            ("h1", "一、投标函与商务承诺"),
            ("", "项目名称：2026年东部成品油管道外腐蚀检测服务，服务期：自合同签订之日起 90 日历天，质保期 1 年。"),
            ("", "本公司郑重承诺：本项目提供终身免费维护，接到通知后 2 小时内到达现场并承担一切连带赔偿责任。"),
            ("h1", "二、技术服务方案"),
            ("", "针对酒泉天然气长输管道高含硫站场特点，本项目将严格按照原西北油田天然气规范执行，交付纸质报告 2 份。"),
        ],
        tables=[[["条款", "招标要求", "响应情况"], ["服务期", "60日历天", "完全响应（60日历天）"]]],
    )
    tender_bytes = _make_docx_bytes(
        [
            ("h1", "第一章 投标人须知前附表"),
            ("", "项目名称：2026年东部成品油管道外腐蚀检测服务；服务期：60日历天；成果交付纸质版 4 份及电子版 1 套；严禁分包。"),
            ("h1", "第三章 技术评分细则"),
            ("", "1. 重难点分析（15分）；2. HSE及应急预案（15分）；3. 培训与外部协调方案（10分）。"),
        ]
    )
    db, library, store, owner_id, project_id, audit_id = _seed_audit(
        tmp_path, filename="终稿标书.docx", raw_bytes=bid_bytes, tender_docx_bytes=tender_bytes
    )

    calls = {"n": 0, "captured_request": None}

    def fake_http(_endpoint: str, req_body: dict, _secret: str, _timeout: int) -> bytes:
        calls["n"] += 1
        calls["captured_request"] = req_body
        return _mock_deepseek_ok_response(
            {
                "overall_assessment": "终稿存在明显跨项目串标（天然气/酒泉字样）、服务期前后矛盾及超范围终身免费承诺，建议交标前逐项修订。",
                "risk_level": "high",
                "dimension_summaries": [
                    {
                        "dimension": "cross_project_contamination",
                        "status": "high_risk",
                        "summary": "技术方案中混入「酒泉天然气长输管道」「西北油田」等明显跨项目残留。",
                    },
                    {
                        "dimension": "commercial_contradictions",
                        "status": "high_risk",
                        "summary": "投标函服务期 90 天与偏差表 60 天前后矛盾，且交付份数 2 份低于招标 4 份要求。",
                    },
                    {
                        "dimension": "technical_scoring_coverage",
                        "status": "warning",
                        "summary": "缺少招标技术评分细则要求的 HSE、应急预案与培训外部协调章节。",
                    },
                ],
                "findings": [
                    {
                        "dimension": "risky_overcommitments",
                        "severity": "medium",
                        "title": "包含未要求的终身免费维护与2小时到场高风险承诺",
                        "location": "一、投标函与商务承诺 · P2",
                        "evidence_quote": "提供终身免费维护，接到通知后 2 小时内到达现场并承担一切连带赔偿责任",
                        "tender_reference": "招标文件未要求终身免费及无限连带责任",
                        "analysis": "超范围承诺在履约纠纷中会显著放大公司法律与成本风险。",
                        "suggestion": "删除「终身免费」「一切连带赔偿责任」，按招标约定明确响应时限。",
                    },
                    {
                        "dimension": "cross_project_contamination",
                        "severity": "high",
                        "title": "技术方案混入旧项目地名与错误介质（酒泉天然气）",
                        "location": "二、技术服务方案 · P4",
                        "evidence_quote": "针对酒泉天然气长输管道高含硫站场特点，本项目将严格按照原西北油田天然气规范执行",
                        "tender_reference": "本项目为 2026年东部成品油管道外腐蚀检测服务",
                        "analysis": "明显为复制历史天然气标书模板未替换干净，评标专家极易认定敷衍或串标。",
                        "suggestion": "全篇替换为本项目「东部成品油管道」工程对象及对应成品油腐蚀检测规范。",
                    },
                ],
                "coverage_note": "已覆盖全部章节与招标评分条款。",
            }
        )

    res = ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, http_caller=fake_http)
    assert calls["n"] == 1
    assert res["has_ai_review"] is True
    assert res["ai_review_risk_level"] == "high"
    assert res["ai_review_finding_count"] == 2
    assert res["ai_review_cost_cny"] is not None

    ai = res["ai_review"]
    assert ai["schema_version"] == ai_mod.AI_REVIEW_SCHEMA_VERSION
    assert ai["model"] == "deepseek-flash"
    assert ai["counts"] == {"total": 2, "high": 1, "medium": 1, "low": 0}
    # Sorted high first, then medium
    assert ai["findings"][0]["severity"] == "high"
    assert ai["findings"][0]["dimension"] == "cross_project_contamination"
    assert ai["findings"][1]["severity"] == "medium"
    # All 4 dimensions are always normalized & returned (even the 4th omitted by model!)
    assert [d["dimension"] for d in ai["dimensions"]] == [
        "cross_project_contamination",
        "commercial_contradictions",
        "technical_scoring_coverage",
        "risky_overcommitments",
    ]
    assert ai["dimensions"][3]["status"] == "warning"
    assert ai["dimensions"][3]["finding_count"] == 1

    # Private captures persisted without secret
    cap_dir = store.resolve(f"projects/{project_id}/final-audits/{audit_id}/ai")
    rid_short = ai["review_id"][:12]
    assert (cap_dir / f"{rid_short}_req.json").is_file()
    assert (cap_dir / f"{rid_short}_resp.bin").is_file()
    assert "test-mock-secret" not in (cap_dir / f"{rid_short}_req.json").read_text(encoding="utf-8")

    # Audit event recorded
    assert any(a["action"] == "final_bid_audit.ai_reviewed" for a in db.audits)

    # Calling again with force=False returns cached result WITHOUT spending another LLM call
    res_cached = ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, force=False, http_caller=fake_http)
    assert calls["n"] == 1
    assert res_cached["ai_review"]["review_id"] == ai["review_id"]

    # Calling with force=True triggers a fresh review
    res_forced = ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, force=True, http_caller=fake_http)
    assert calls["n"] == 2
    assert res_forced["ai_review"]["review_id"] != ai["review_id"]


def test_ai_semantic_deep_review_blocks_pure_scanned_pdf_and_offline_mode(tmp_path: Path, monkeypatch):
    # 1. Pure scanned PDF blocked with 422 before any model call
    scanned_pdf = _make_scanned_only_pdf()
    db, library, _, owner_id, project_id, audit_id = _seed_audit(
        tmp_path / "scan", filename="纯扫描终稿.pdf", raw_bytes=scanned_pdf
    )
    called = {"n": 0}

    def should_not_call(*_args, **_kwargs):
        called["n"] += 1
        return b""

    with pytest.raises(ai_mod.FinalBidAiReviewError) as exc_scan:
        ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, http_caller=should_not_call)
    assert exc_scan.value.status == 422
    assert exc_scan.value.code == "final_audit_ai_unreadable_scan"
    assert called["n"] == 0

    # 2. Text PDF in offline backend returns explicit 409
    text_pdf = _make_text_pdf(
        [
            "一、投标函",
            "项目名称：2026年东部成品油管道外腐蚀检测服务，投标人：青岛雅合科技发展有限公司。",
            "本公司完全响应招标文件全部商务与技术要求，服务期 60 日历天，质保期 12 个月，交付成果报告 4 份。",
            "二、技术方案与实施保障",
            "本项目设置项目经理与专职安全员，制定详尽 HSE 管理方案、应急预案与人员培训计划。",
        ]
    )
    db2, library2, _, owner2, proj2, aid2 = _seed_audit(tmp_path / "txtpdf", filename="文字版终稿.pdf", raw_bytes=text_pdf)
    monkeypatch.setenv("COMPANY_BID_PLATFORM_BACKEND", "offline")
    with pytest.raises(ai_mod.FinalBidAiReviewError) as exc_off:
        ai_mod.run_final_bid_ai_review(db2, library2, owner2, proj2, aid2)
    assert exc_off.value.status == 409
    assert exc_off.value.code == "final_audit_ai_offline"


def test_ai_semantic_deep_review_api_route_with_fastapi_client(tmp_path: Path, monkeypatch):
    text_pdf = _make_text_pdf(
        [
            "一、投标函",
            "项目名称：2026年东部成品油管道外腐蚀检测服务，投标人：青岛雅合科技发展有限公司。",
            "本公司承诺完全响应服务期 60 日历天与交付成果 4 份要求，严格执行不转包不分包条款。",
            "二、技术方案与 HSE 应急预案",
            "本项目编制了完整的重难点分析、质量控制、HSE 保障、应急预案及运维培训方案。",
        ]
    )
    db, library, _, owner_id, project_id, audit_id = _seed_audit(
        tmp_path, filename="终稿交付.pdf", raw_bytes=text_pdf
    )

    def _fake_run(db_arg, lib_arg, actor_arg, proj_arg, audit_arg, *, force=False):
        return ai_mod.run_final_bid_ai_review(
            db_arg,
            lib_arg,
            actor_arg,
            proj_arg,
            audit_arg,
            force=force,
            http_caller=lambda *_a: _mock_deepseek_ok_response(
                {
                    "overall_assessment": "终稿语义一致性良好，未见跨项目串标或高风险超范围承诺。",
                    "risk_level": "low",
                    "dimension_summaries": [
                        {"dimension": "cross_project_contamination", "status": "pass", "summary": "未见串标。"},
                        {"dimension": "commercial_contradictions", "status": "pass", "summary": "条款一致。"},
                        {"dimension": "technical_scoring_coverage", "status": "pass", "summary": "要点齐全。"},
                        {"dimension": "risky_overcommitments", "status": "pass", "summary": "无超范围承诺。"},
                    ],
                    "findings": [],
                    "coverage_note": "全文已复核。",
                }
            ),
        )

    monkeypatch.setattr("company_bid.platform.final_bid_audit_api.run_final_bid_ai_review", _fake_run)

    app = FastAPI()
    install_final_bid_audit_routes(app, db, library, lambda: {"user_id": owner_id, "role": "member"})
    client = TestClient(app)

    resp = client.post(f"/projects/{project_id}/final-audits/{audit_id}/ai-review", json={"force": False})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["has_ai_review"] is True
    assert body["ai_review"]["risk_level"] == "low"
    assert body["ai_review"]["counts"]["total"] == 0
    assert len(body["ai_review"]["dimensions"]) == 4


def test_ai_semantic_deep_review_rejects_malformed_model_json_and_keeps_capture(tmp_path: Path):
    bid_bytes = _make_docx_bytes(
        [
            ("h1", "一、投标函"),
            ("", "项目名称：2026年东部成品油管道外腐蚀检测服务，投标人：青岛雅合科技发展有限公司。本公司郑重承诺完全响应招标文件全部商务条款、服务期 60 日历天、质保期 12 个月及交付成果份数要求，严格遵守不分包转包规定。"),
        ]
    )
    db, library, store, owner_id, project_id, audit_id = _seed_audit(
        tmp_path, filename="终稿.docx", raw_bytes=bid_bytes
    )

    def bad_json_http(_endpoint: str, _req: dict, _secret: str, _timeout: int) -> bytes:
        return json.dumps(
            {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{not-valid-json"}}],
                "usage": {
                    "prompt_tokens": 500,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 500,
                    "completion_tokens": 20,
                    "total_tokens": 520,
                },
            }
        ).encode("utf-8")

    with pytest.raises(ai_mod.FinalBidAiReviewError) as exc:
        ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, http_caller=bad_json_http)
    assert exc.value.status == 502
    assert exc.value.code == "final_audit_ai_response_invalid"
    # Raw response capture preserved for administrator diagnosis
    cap_dir = store.resolve(f"projects/{project_id}/final-audits/{audit_id}/ai")
    assert any(p.name.endswith("_resp.bin") for p in cap_dir.iterdir())
    # Audit row was NOT polluted with invalid AI review
    assert db.state["rows"][audit_id]["ai_review_json"] is None


def test_ai_semantic_deep_review_redacts_all_bid_pricing_and_blocks_leaks(tmp_path: Path):
    bid_bytes = _make_docx_bytes(
        [
            ("h1", "一、投标函"),
            (
                "",
                "项目名称：2026年东部成品油管道外腐蚀检测服务；投标总价为人民币（大写）壹佰肆拾捌万伍仟元整"
                "（小写：￥1,485,000.00 元，即 148.50 万元）；不含税总价：1400943.40，增值税税额：84056.60。"
                "报价下浮率：5.2%，折扣率 94.8%。",
            ),
            (
                "",
                "服务期：60日历天；质保期：12个月；交付纸质报告 4 份；预付款比例 30%，验收合格后支付 70%。"
                "作业管段直径 DN500，总长 128.5 km。",
            ),
            ("h1", "二、分项报价明细表"),
            ("", "本分项报价单价均含税，单价 3,200.00 元/km，综合合价 160,000.00 元。"),
        ],
        tables=[
            [
                ["序号", "服务项目名称", "单位", "数量", "含税单价(元)", "含税合价(元)"],
                ["1", "东部成品油管道外腐蚀检测", "km", "50", "3200.00", "160000.00"],
                ["2", "杂散电流干扰测试与评估", "处", "15", "88333.33", "1325000.00"],
                ["合计", "", "", "", "", "1485000.00"],
            ],
            [
                ["投标总价（大写）", "壹佰肆拾捌万伍仟元整"],
                ["投标总价（小写）", "1,485,000.00"],
                ["报价下浮率", "5.2%"],
            ],
        ],
    )
    db, library, store, owner_id, project_id, audit_id = _seed_audit(
        tmp_path, filename="终稿_报价148.50万元.docx", raw_bytes=bid_bytes
    )
    # Seed deterministic report with real totals & a pricing blocker containing real numbers
    db.state["rows"][audit_id]["report_json"]["pricing"] = {
        "totals_found": [{"source": "投标函", "location": "P1", "yuan": 1485000.0, "wan": 148.5}],
        "canonical_total_yuan": 1485000.0,
        "canonical_total_wan": 148.5,
    }
    db.state["rows"][audit_id]["report_json"]["findings"] = [
        {
            "check_id": "pricing_and_arithmetic",
            "severity": "blocker",
            "title": "报价超限价：148.50万元（1,485,000.00元）> 140万元",
            "location": "一、投标函 · P1",
        }
    ]

    captured = {}

    def inspect_http(_endpoint: str, req_body: dict, _secret: str, _timeout: int) -> bytes:
        captured["wire"] = json.dumps(req_body, ensure_ascii=False)
        return _mock_deepseek_ok_response(
            {
                "overall_assessment": "脱敏后语义复核通过，未见串标或高风险超范围承诺。",
                "risk_level": "low",
                "dimension_summaries": [
                    {"dimension": "cross_project_contamination", "status": "pass", "summary": "无串标。"},
                    {"dimension": "commercial_contradictions", "status": "pass", "summary": "无商务矛盾。"},
                    {"dimension": "technical_scoring_coverage", "status": "pass", "summary": "方案完整。"},
                    {"dimension": "risky_overcommitments", "status": "pass", "summary": "无超范围承诺。"},
                ],
                "findings": [],
                "coverage_note": "已复核脱敏终稿。",
            }
        )

    res = ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, http_caller=inspect_http)
    wire = captured["wire"]

    # Zero bid pricing leaks in outbound wire AND stored request capture
    forbidden_secrets = [
        "壹佰肆拾捌万伍仟元整",
        "1,485,000",
        "1485000",
        "148.50",
        "148.5",
        "1400943",
        "84056",
        "3,200.00",
        "3200.00",
        "160,000",
        "160000",
        "88333.33",
        "1325000",
        "5.2%",
        "94.8%",
    ]
    for token in forbidden_secrets:
        assert token not in wire, f"Sensitive bid pricing leaked into outbound DeepSeek request: {token}"

    # Verify non-price commercial & technical details remain intact for semantic review
    for preserved in ["60日历天", "12个月", "4 份", "预付款比例 30%", "DN500", "128.5 km", "东部成品油管道外腐蚀检测"]:
        assert preserved in wire, f"Non-price fact unexpectedly stripped: {preserved}"

    # Verify redaction markers and metadata
    assert ai_mod.REDACTED_BID_AMOUNT in wire
    assert ai_mod.REDACTED_BID_UPPER in wire
    assert ai_mod.REDACTED_BID_DISCOUNT in wire

    pr = res["ai_review"]["pricing_redaction"]
    assert pr["enabled"] is True
    assert pr["preflight_verified"] is True
    assert pr["masked_items_count"] >= 10
    assert pr["masked_pricing_tables"] >= 2

    # Stored request capture on disk is also 100% redacted
    rid_short = res["ai_review"]["review_id"][:12]
    req_disk = store.resolve(f"projects/{project_id}/final-audits/{audit_id}/ai/{rid_short}_req.json").read_text(encoding="utf-8")
    for token in forbidden_secrets:
        assert token not in req_disk

    # Pre-flight hard gate independently blocks any unredacted leak
    with pytest.raises(ai_mod.FinalBidAiReviewError) as exc_gate1:
        ai_mod.verify_no_bid_pricing_leaked({"final_bid": {"sections": [{"text": "总价 ￥125,000.00"}]}})
    assert exc_gate1.value.code == "final_audit_ai_pricing_redaction_failed"

    with pytest.raises(ai_mod.FinalBidAiReviewError) as exc_gate2:
        ai_mod.verify_no_bid_pricing_leaked(
            {"final_bid": {"sections": [{"text": "残留数字 1485000.00"}]}},
            {"totals_found": [{"yuan": 1485000.0, "wan": 148.5}]},
        )
    assert exc_gate2.value.code == "final_audit_ai_pricing_redaction_failed"


def test_pricing_redaction_preserves_non_pricing_commercial_figures_without_weakening_bid_guard(tmp_path: Path):
    """Registered capital, bid/performance bonds, liquidated damages, insurance, revenue and tender thresholds stay readable."""
    bid_bytes = _make_docx_bytes(
        [
            ("h1", "一、投标人基本情况与商务响应"),
            (
                "",
                "本公司注册资本5000万元，2025年度营业收入1.2亿元，净资产8000万元。"
                "本项目投标保证金为人民币10万元（大写：壹拾万元整），履约保证金为50万元；"
                "逾期完工每日违约金5000元，安全违章每次罚款2000元，人身意外险保额不低于100万元。"
                "完全响应招标要求单项合同金额不低于500万元的类似业绩门槛。",
            ),
            (
                "",
                "本次投标总价为人民币1,485,000.00元（大写：壹佰肆拾捌万伍仟元整），下浮率5.2%。"
                "违约金以投标总价1,485,000.00元为计算基数。本公司注册资本充足，本次报价998,000元。",
            ),
            ("h1", "二、分项报价表"),
            ("", "质保金预留 148,500.00 元，投标总价 1,485,000.00 元。"),
            ("h1", "三、投标人基本情况表"),
            ("", "以下为本单位注册与保证金基本情况："),
        ],
        tables=[
            [
                ["基本项", "内容"],
                ["注册资本", "5000万元"],
                ["投标保证金", "人民币10万元"],
                ["履约保函", "50万元"],
            ],
        ],
    )
    db, library, _store, owner_id, project_id, audit_id = _seed_audit(
        tmp_path, filename="终稿_含商务非报价条款.docx", raw_bytes=bid_bytes
    )
    db.state["rows"][audit_id]["report_json"]["pricing"] = {
        "totals_found": [{"source": "投标函", "location": "P2", "yuan": 1485000.0, "wan": 148.5}],
    }

    captured = {}

    def inspect_http(_endpoint: str, req_body: dict, _secret: str, _timeout: int) -> bytes:
        captured["wire"] = json.dumps(req_body, ensure_ascii=False)
        return _mock_deepseek_ok_response(
            {
                "overall_assessment": "核验通过。",
                "risk_level": "low",
                "dimension_summaries": [
                    {"dimension": "cross_project_contamination", "status": "pass", "summary": "ok"},
                    {"dimension": "commercial_contradictions", "status": "pass", "summary": "ok"},
                    {"dimension": "technical_scoring_coverage", "status": "pass", "summary": "ok"},
                    {"dimension": "risky_overcommitments", "status": "pass", "summary": "ok"},
                ],
                "findings": [],
                "coverage_note": "ok",
            }
        )

    ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, http_caller=inspect_http)
    wire = captured["wire"]

    # Non-pricing commercial/entity facts ARE preserved for semantic compliance checking
    for kept in [
        "注册资本5000万元",
        "营业收入1.2亿元",
        "净资产8000万元",
        "投标保证金为人民币10万元(大写:壹拾万元整)",
        "履约保证金为50万元",
        "每日违约金5000元",
        "每次罚款2000元",
        "人身意外险保额不低于100万元",
        "单项合同金额不低于500万元",
        "注册资本 | 5000万元",
        "投标保证金 | 人民币10万元",
        "履约保函 | 50万元",
    ]:
        assert kept in wire, f"Expected non-pricing commercial figure to be preserved: {kept}"

    # Actual bid pricing & pricing-section numbers remain 100% masked (including adversarial mixed & cross-comma clauses!)
    for secret in ["1,485,000", "1485000", "壹佰肆拾捌万伍仟元整", "5.2%", "148,500", "998,000"]:
        assert secret not in wire, f"Actual bid pricing leaked into outbound payload: {secret}"

    # Even if an adversarial clause uses a safe keyword with the exact bid total, the exact-total gate still blocks!
    with pytest.raises(ai_mod.FinalBidAiReviewError) as exc_adv:
        ai_mod.verify_no_bid_pricing_leaked(
            {"final_bid": {"sections": [{"text": "违约金 1,485,000.00元"}]}},
            {"totals_found": [{"yuan": 1485000.0, "wan": 148.5}]},
        )
    assert exc_adv.value.code == "final_audit_ai_pricing_redaction_failed"


def test_pack_final_bid_digest_injects_inline_embedded_chart_anchors():
    """Image-only subsections (e.g. Gantt chart under 10.3.1 or HSE table under 10.1.3.2) emit inline image anchors so AI never flags them as empty."""
    from company_bid.platform.final_bid_audit import DocImageInfo, DocParagraph, DocumentView

    view = DocumentView(
        paragraphs=[
            DocParagraph(1, "10.3项目服务计划及措施", "", "10.3项目服务计划及措施", False, "", page=247),
            DocParagraph(2, "10.3项目服务计划及措施", "", "10.3.1项目总体服务计划时间安排", False, "", page=247),
            DocParagraph(3, "10.3项目服务计划及措施", "", "10.3.2进度保证措施", False, "", page=247),
            DocParagraph(4, "10.3项目服务计划及措施", "", "10.3.2.1主要施工机械设备保证措施", False, "", page=247),
            DocParagraph(5, "10.3项目服务计划及措施", "", "项目启动同步完成施工机械设备全周期筹备。", False, "", page=247),
        ],
        tables=[],
        extras=[],
        images=[DocImageInfo("pdf:p247:/IM1160", "abc123", 2048, 911, "DCTDecode", page=247)],
        chapter_order=["10.3项目服务计划及措施"],
        chapter_stats={"10.3项目服务计划及措施": {"paragraphs": 5, "tables": 0, "chars": 90, "images": 1, "todos": 0}},
        total_chars=90,
    )
    digest = ai_mod._pack_final_bid_digest(view, source_format="pdf")
    lines = digest["sections"][0]["text"].splitlines()
    idx_1031 = next(i for i, ln in enumerate(lines) if "10.3.1项目总体服务计划时间安排" in ln)
    idx_1032 = next(i for i, ln in enumerate(lines) if "10.3.2进度保证措施" in ln)
    # Image anchor is injected DIRECTLY between 10.3.1 and 10.3.2!
    assert idx_1032 == idx_1031 + 2
    assert "嵌有 1 张图片/图表" in lines[idx_1031 + 1]
    assert "2048×911" in lines[idx_1031 + 1]
    assert "并非空白章节" in lines[idx_1031 + 1]


def test_ai_semantic_deep_review_retries_transient_failure_up_to_two(tmp_path: Path):
    bid_bytes = _make_docx_bytes(
        [
            ("h1", "一、投标函"),
            ("", "项目名称：2026年东部成品油管道外腐蚀检测服务，投标人：青岛雅合科技发展有限公司。本公司完全响应服务期 60 日历天、质保期 12 个月与交付成果份数要求，严格遵守不分包转包规定。"),
        ]
    )
    db, library, _, owner_id, project_id, audit_id = _seed_audit(
        tmp_path, filename="终稿重试.docx", raw_bytes=bid_bytes
    )
    attempts = {"n": 0}

    def _flaky_http(_endpoint: str, _req: dict, _secret: str, _timeout: int) -> bytes:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("connection reset")
        if attempts["n"] == 2:
            return json.dumps(
                {
                    "choices": [{"finish_reason": "stop", "message": {"content": "{bad-json"}}],
                    "usage": {
                        "prompt_tokens": 400,
                        "prompt_cache_hit_tokens": 0,
                        "prompt_cache_miss_tokens": 400,
                        "completion_tokens": 20,
                    },
                }
            ).encode("utf-8")
        return _mock_deepseek_ok_response(
            {
                "overall_assessment": "重试后完成语义复核，未见明显异常。",
                "risk_level": "low",
                "dimension_summaries": [],
                "findings": [],
                "coverage_note": "已覆盖全文。",
            }
        )

    res = ai_mod.run_final_bid_ai_review(db, library, owner_id, project_id, audit_id, http_caller=_flaky_http)
    assert attempts["n"] == 3
    assert res["has_ai_review"] is True
    assert res["ai_review"]["risk_level"] == "low"



