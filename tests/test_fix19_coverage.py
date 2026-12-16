from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from company_bid.platform import standalone_bid_audit, standalone_llm_auditor
from company_bid.platform.final_bid_audit import (
    AuditContext,
    DocParagraph,
    DocumentView,
    _check_pricing_and_arithmetic,
    _check_wps_and_layout,
    load_final_bid_audit_file,
)
from company_bid.platform.standalone_bid_audit import (
    _append_manual_conflict_warnings,
    _merge_proof_checks_into_report,
    load_standalone_audit_file,
)
from company_bid.platform.standalone_llm_auditor import (
    BodySemanticFinding,
    BodySemanticsLLMOutput,
    _converge_perf_missing_qual_findings,
    _is_redacted_amount_gate_false_positive,
)


def _proof(**overrides):
    data = {
        "findings": [],
        "ocr": {"status": "completed", "message": "OCR完成"},
        "performance": {"counts": {"total": 0}},
        "qualifications": [],
        "credit_screenshots": [],
        "personnel": [],
        "llm_audit": {
            "status": "completed",
            "modules": {
                "body_semantics": {
                    "status": "completed",
                    "finding_count": 0,
                }
            },
        },
    }
    data.update(overrides)
    return data


def _report(**overrides):
    data = {
        "overall_status": "pass",
        "checks": [
            {
                "check_id": "pricing_and_arithmetic",
                "label": "报价与算术核验",
                "category": "rules",
                "status": "pass",
                "blocker_count": 0,
                "warning_count": 0,
                "info_count": 0,
                "summary": "报价核验通过",
            },
            {
                "check_id": "wps_and_layout",
                "label": "目录与格式检查",
                "category": "format",
                "status": "pass",
                "blocker_count": 0,
                "warning_count": 0,
                "info_count": 0,
                "summary": "目录格式检查通过",
            },
        ],
        "findings": [],
        "pricing": {"within_ceiling": True},
    }
    data.update(overrides)
    return data


def _check(merged, check_id):
    return next(c for c in merged["checks"] if c["check_id"] == check_id)


def test_clean_complete_checks_stay_pass():
    merged = _merge_proof_checks_into_report(_report(), _proof())
    assert merged["overall_status"] == "pass"
    assert merged["counts"] == {
        "blocker": 0,
        "warning": 0,
        "info": 0,
        "checks_total": 6,
        "checks_passed": 6,
    }
    assert not any("待人工复核" in str(f) for f in merged["findings"])


def test_unchecked_gaps_warn_and_mark_manual_review():
    proof = _proof(
        ocr={"status": "skipped", "message": "未开启扫描件识图"},
        llm_audit={"status": "offline", "modules": {}},
    )
    report = _report(pricing={"within_ceiling": None})
    merged = _merge_proof_checks_into_report(
        report,
        proof,
        wps_result={"status": "skipped", "error_reason": None},
        source_format="docx",
    )
    assert merged["overall_status"] == "warning"
    warnings = [f for f in merged["findings"] if f["severity"] == "warning"]
    assert len(warnings) == 6
    assert merged["counts"]["warning"] == len(warnings)
    assert merged["counts"]["checks_passed"] == 0
    for cid in (
        "proof_performance_suitability",
        "proof_qual_and_credit",
        "proof_personnel_consistency",
        "ai_body_semantics",
        "pricing_and_arithmetic",
        "wps_and_layout",
    ):
        chk = _check(merged, cid)
        assert chk["status"] == "warning"
        assert "待人工复核" in chk["summary"]
        related = [
            f for f in merged["findings"]
            if f["check_id"] == cid and f["severity"] == "warning"
        ]
        assert len(related) == 1
        assert chk["warning_count"] == 1


@pytest.mark.parametrize("status", ["skipped", "unavailable", "failed", "partial", "incomplete"])
def test_ocr_gap_status_variants_do_not_pass(status):
    merged = _merge_proof_checks_into_report(_report(), _proof(ocr={"status": status}))
    assert merged["overall_status"] == "warning"
    for cid in (
        "proof_performance_suitability",
        "proof_qual_and_credit",
        "proof_personnel_consistency",
    ):
        chk = _check(merged, cid)
        assert chk["status"] == "warning"
        assert "待人工复核" in chk["summary"]
    assert merged["counts"]["warning"] == sum(
        1 for f in merged["findings"] if f["severity"] == "warning"
    )


def test_existing_blockers_and_warnings_are_preserved_without_duplicate_gap_spam():
    existing_blocker = {
        "check_id": "proof_performance_suitability",
        "severity": "blocker",
        "title": "业绩不满足",
        "location": "p2",
    }
    existing_warning = {
        "check_id": "ai_body_semantics",
        "severity": "warning",
        "title": "高风险承诺",
        "location": "p3",
    }
    existing_info = {
        "check_id": "proof_qual_and_credit",
        "severity": "info",
        "title": "提示",
        "location": "p4",
    }
    proof = _proof(
        ocr={"status": "unavailable"},
        findings=[existing_blocker, existing_warning, existing_info],
        llm_audit={"status": "offline", "modules": {}},
    )
    merged = _merge_proof_checks_into_report(
        _report(pricing={"within_ceiling": None}),
        proof,
        wps_result={"status": "failed", "error_reason": "COM错误"},
        source_format="docx",
    )
    assert merged["overall_status"] == "fail"
    findings = merged["findings"]
    assert existing_blocker in findings
    assert existing_warning in findings
    assert existing_info in findings
    perf = _check(merged, "proof_performance_suitability")
    assert perf["status"] == "fail"
    assert perf["blocker_count"] == 1
    assert perf["warning_count"] == 0
    assert sum(
        1 for f in findings
        if f.get("check_id") == "proof_performance_suitability" and f["severity"] == "warning"
    ) == 0
    body = _check(merged, "ai_body_semantics")
    assert body["status"] == "warning"
    assert body["warning_count"] == 1
    assert sum(
        1 for f in findings
        if f.get("check_id") == "ai_body_semantics" and f["severity"] == "warning"
    ) == 1
    qual = _check(merged, "proof_qual_and_credit")
    assert qual["status"] == "warning"
    assert qual["info_count"] == 1
    assert qual["warning_count"] == 1
    assert merged["counts"]["blocker"] == 1
    assert merged["counts"]["warning"] == sum(
        1 for f in findings if f["severity"] == "warning"
    )
    assert merged["counts"]["info"] == 1


def test_wps_gap_only_for_docx_and_optional_args_backward_compatible():
    merged = _merge_proof_checks_into_report(_report(), _proof())
    assert merged["overall_status"] == "pass"
    pdf = _merge_proof_checks_into_report(
        _report(),
        _proof(),
        wps_result={"status": "skipped"},
        source_format="pdf",
    )
    assert pdf["overall_status"] == "pass"
    docx = _merge_proof_checks_into_report(
        _report(),
        _proof(),
        wps_result={"status": "skipped"},
        source_format="docx",
    )
    assert docx["overall_status"] == "warning"
    chk = _check(docx, "wps_and_layout")
    assert chk["status"] == "warning"
    assert "待人工复核" in chk["summary"]


def test_manual_ceiling_and_deadline_conflicts_emit_warnings():
    report = _report()
    report["checks"].append({
        "check_id": "dates_and_deadline",
        "label": "签署日期与开标截止逻辑",
        "category": "dates_compliance",
        "status": "pass",
        "blocker_count": 0,
        "warning_count": 0,
        "info_count": 0,
        "summary": "已核查落款签署日期逻辑，未见超期或授权倒挂",
    })
    report["counts"] = {
        "blocker": 0,
        "warning": 0,
        "info": 0,
        "checks_total": 3,
        "checks_passed": 3,
    }
    added = _append_manual_conflict_warnings(
        report,
        ceiling_wan=Decimal("120"),
        tender_criteria={"ceiling_yuan": "1000000.00", "bid_deadline": "2026-01-02"},
        bid_deadline=date(2026, 1, 3),
    )
    assert len(added) == 2
    pricing_f = next(f for f in added if f["check_id"] == "pricing_and_arithmetic")
    assert pricing_f["severity"] == "warning"
    assert pricing_f["title"] == "手填最高限价与招标文件识别值不一致，已按手填值核算"
    assert "1,200,000.00" in pricing_f["detail"]
    assert "1,000,000.00" in pricing_f["detail"]
    assert "招标原件与补遗" in pricing_f["detail"]
    deadline_f = next(f for f in added if f["check_id"] == "dates_and_deadline")
    assert deadline_f["severity"] == "warning"
    assert "2026-01-03" in deadline_f["detail"]
    assert "2026-01-02" in deadline_f["detail"]
    assert "招标原件与补遗" in deadline_f["detail"]

    pricing = _check(report, "pricing_and_arithmetic")
    dates = _check(report, "dates_and_deadline")
    assert pricing["status"] == "warning"
    assert pricing["warning_count"] == 1
    assert dates["status"] == "warning"
    assert dates["warning_count"] == 1
    assert report["counts"]["warning"] == 2
    assert report["counts"]["checks_total"] == 3
    assert report["counts"]["checks_passed"] == 1
    assert report["overall_status"] == "warning"

    clean = _report()
    assert _append_manual_conflict_warnings(
        clean,
        ceiling_wan=Decimal("100"),
        tender_criteria={"ceiling_wan": "100", "bid_deadline": "2026-01-03"},
        bid_deadline=date(2026, 1, 3),
    ) == []


def test_ai_body_semantics_summary_not_duplicated():
    proof = _proof(
        llm_audit={
            "status": "failed",
            "modules": {"body_semantics": {"status": "failed"}},
        }
    )
    merged = _merge_proof_checks_into_report(_report(), proof)
    summary = _check(merged, "ai_body_semantics")["summary"]
    assert summary == "正文语义核验失败未完成，未覆盖项待人工复核"
    assert summary.count("未覆盖项待人工复核") == 1


def test_wps_unrefreshed_summary_does_not_claim_check_passed():
    for status, expect_finding in (("skipped", False), ("unavailable", True)):
        ctx = AuditContext(
            doc=None,
            view=DocumentView([], [], [], [], [], {}, 0),
            raw_bytes=b"",
            filename="终稿.docx",
            source_format="docx",
            wps_result={"status": status, "error_reason": None},
        )
        findings, summary = _check_wps_and_layout(ctx)
        assert bool(findings) is expect_finding
        assert "检查通过" not in summary
        assert "WPS 刷域未执行" in summary
        assert "目录与页码待人工核对" in summary


def test_perf_summary_uses_tentative_wording():
    proof = _proof(
        performance={
            "counts": {
                "total": 2,
                "preliminary_pass": 1,
                "needs_review": 1,
                "likely_unqualified": 0,
            }
        }
    )
    merged = _merge_proof_checks_into_report(_report(), proof)
    summary = _check(merged, "proof_performance_suitability")["summary"]
    assert "初步达标" not in summary
    assert "初筛符合（待核）" in summary


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, row):
        self._row = row

    def execute(self, sql, params=()):
        return _FakeResult(self._row)


class _FakeTx:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *exc):
        return False


class _FakeDB:
    def __init__(self, row):
        self._conn = _FakeConn(row)

    def _transaction(self):
        return _FakeTx(self._conn)

    def _project(self, *args, **kwargs):
        return None


class _FakeStore:
    def __init__(self, path):
        self._path = path

    def resolve(self, key):
        return self._path


def test_refreshed_download_filenames_use_neutral_wording(tmp_path, monkeypatch):
    out = tmp_path / "out.bin"
    out.write_bytes(b"demo")
    row = {
        "original_filename": "示范标书.docx",
        "version_no": 2,
        "source_storage_key": "source.docx",
        "refreshed_docx_key": "refreshed.docx",
        "refreshed_pdf_key": "refreshed.pdf",
    }
    db = _FakeDB(row)
    store = _FakeStore(out)
    monkeypatch.setattr(standalone_bid_audit, "_require_case", lambda *a, **k: {})
    _, _, docx_name = load_standalone_audit_file(db, store, "u", "c", "a", "refreshed_docx")
    assert docx_name == "示范标书_v2_目录更新版.docx"
    _, _, pdf_name = load_standalone_audit_file(db, store, "u", "c", "a", "refreshed_pdf")
    assert pdf_name == "示范标书_v2_目录更新版_待核对.pdf"
    _, _, final_docx = load_final_bid_audit_file(db, store, "u", "p", "a", "refreshed_docx")
    assert final_docx == "示范标书_v2_目录更新版.docx"
    _, _, final_pdf = load_final_bid_audit_file(db, store, "u", "p", "a", "refreshed_pdf")
    assert final_pdf == "示范标书_v2_目录更新版_待核对.pdf"


def test_ceiling_blocker_uses_bid_snippet():
    text = "投标总报价：人民币壹佰贰拾万元整（小写：¥1,200,000.00元）"
    view = DocumentView(
        [DocParagraph(0, "投标函", "", text, False, "")],
        [], [], [], ["投标函"], {}, len(text),
    )
    ctx = AuditContext(
        doc=None,
        view=view,
        raw_bytes=b"",
        filename="终稿.docx",
        source_format="docx",
        ceiling_yuan=Decimal("1000000.00"),
        ceiling_source="招标最高投标限价",
        price_terms={
            "ceiling_yuan": "1000000.00",
            "basis": "unspecified",
            "comparison": "le",
            "quote": "招标限价原文",
        },
    )
    findings, _ = _check_pricing_and_arithmetic(ctx)
    blocker = next(f for f in findings if "超过最高投标限价" in f["title"])
    assert "1,200,000.00" in blocker["snippet"]
    assert blocker["snippet"] != "招标限价原文"


def test_perf_detected_filters_missing_performance_qual_finding():
    perf_false_positive = {
        "check_id": "proof_qual_and_credit",
        "severity": "warning",
        "title": "疑似缺少招标要求的企业资质/文件：类似项目业绩合同",
        "detail": "资格证明章节未见到类似项目业绩合同。",
        "location": "资格证明章节",
    }
    real_missing_qual = {
        "check_id": "proof_qual_and_credit",
        "severity": "warning",
        "title": "疑似缺少招标要求的企业资质/文件：安全生产许可证",
        "detail": "资格证明章节未见到安全生产许可证。",
        "location": "资格证明章节",
    }
    other_check = {
        "check_id": "proof_other",
        "severity": "warning",
        "title": "疑似缺少类似项目业绩",
        "detail": "",
        "location": "正文",
    }
    all_findings = [perf_false_positive, real_missing_qual, other_check]
    assert _converge_perf_missing_qual_findings(all_findings, []) == all_findings
    kept = _converge_perf_missing_qual_findings(all_findings, [{"title": "已检出业绩合同"}])
    assert perf_false_positive not in kept
    assert real_missing_qual in kept
    assert other_check in kept


def test_body_semantics_passes_deadline_and_filters_redacted_gate_fp(monkeypatch):
    captured = {}
    fake_parsed = BodySemanticsLLMOutput(
        findings=[
            BodySemanticFinding(
                dimension="form_and_fact_consistency",
                severity="warning",
                basis="bid",
                title="业绩合同金额已脱敏无法核对业绩门槛",
                location="正文",
                snippet="[已脱敏-报价金额]",
                detail="正文金额显示为 [已脱敏-报价金额]，无法核对业绩门槛。",
                suggestion="请核对。",
            )
        ],
        checked_summary="已核对",
    )

    def _fake_call(**kwargs):
        captured.update(kwargs)
        return fake_parsed, {"status": "completed"}

    monkeypatch.setattr(standalone_llm_auditor, "_call_scoped_deepseek", _fake_call)
    monkeypatch.setattr(
        standalone_llm_auditor, "verify_no_bid_pricing_leaked", lambda payload, meta: None
    )
    text = "本项目服务方案及实施组织内容说明，包含人员配置与进度安排。" * 8
    view = DocumentView(
        [DocParagraph(0, "正文", "", text, False, "")],
        [], [], [], ["正文"], {}, len(text),
    )
    findings, meta = standalone_llm_auditor.audit_body_semantics_llm(
        view, "docx", {}, ref_date=date(2026, 5, 1), pricing_meta={}, store=None, db=None
    )
    assert findings == []
    assert meta["finding_count"] == 0
    assert captured["payload"]["effective_bid_deadline"] == "2026-05-01"
    assert "effective_bid_deadline" in captured["instructions"]
    assert _is_redacted_amount_gate_false_positive(
        "[已脱敏-报价金额]无法核对业绩门槛"
    )
    assert not _is_redacted_amount_gate_false_positive("工期与承诺不一致", "正文工期存在矛盾。")
