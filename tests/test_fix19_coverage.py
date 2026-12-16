from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from company_bid.platform.final_bid_audit import (
    AuditContext,
    DocumentView,
    _check_wps_and_layout,
)
from company_bid.platform.standalone_bid_audit import (
    _append_manual_conflict_warnings,
    _merge_proof_checks_into_report,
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
