"""Standalone Final Bid Audit Center service layer.

Allows any colleague to upload a finished bid (DOCX or PDF) + optional tender file
directly without creating a bid-writing project or maintaining a company archive.
Combines:
  1. All 8 deterministic zero-LLM checks from `final_bid_audit.py`
  2. Zero-library intranet GPU PaddleOCR proof & performance suitability audit
     from `bid_proof_auditor.py`
  3. Optional real WPS COM TOC/field refresh + delivery PDF export
  4. On-demand 5-dimension DeepSeek AI semantic deep review (including redacted
     performance relevance & proof doubt review)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from docx import Document
from pypdf import PdfReader

from ..storage import LocalStore
from .archive_assistant_provider import backend as _llm_backend
from .bid_proof_auditor import (
    DEFAULT_MAX_OCR_IMAGES,
    audit_bid_proofs,
    extract_tender_audit_criteria,
    extract_tender_bundle_criteria,
)
from .db import Conflict, Database, NotFound
from .final_bid_ai_review import (
    AI_DIMENSION_LABEL_MAP,
    AI_REVIEW_SCHEMA_VERSION,
    FinalBidAiReviewError,
    _call_deepseek_once,
    _extract_targeted_tender_digest,
    _normalize_dimension_summaries,
    _pack_final_bid_digest,
    redact_bid_pricing_text,
    verify_no_bid_pricing_leaked,
)
from .final_bid_audit import (
    AuditContext,
    FinalBidValidationError,
    PDF_MEDIA_TYPE,
    _extract_document_view,
    _extract_pdf_document_view,
    _load_company_context,
    _load_docx_with_rescue,
    _load_pdf_with_validation,
    _run_wps_refresh,
    _store_immutable_bytes,
    enrich_findings_with_document_locators,
    evaluate_final_bid,
    extract_pdf_section_page_map,
    extract_reference_facts_from_texts,
)
from .standalone_audit_progress import StandaloneAuditProgress, is_valid_progress_id
from .standalone_llm_auditor import enhance_proof_audit_with_llm, extract_tender_criteria_llm
from .store import DOCX_MEDIA_TYPE

logger = logging.getLogger(__name__)


def _require_case(conn, db: Database, actor_id: str, case_id: str, *, write: bool = False) -> dict:
    actor = db._actor(conn, actor_id, lock=write)
    suffix = " FOR UPDATE" if write else ""
    row = conn.execute(
        "SELECT * FROM standalone_audit_cases WHERE case_id = %s AND NOT archived" + suffix,
        (case_id,),
    ).fetchone()
    if row is None:
        raise NotFound("未找到该独立审标记录")
    if actor["role"] != "superadmin" and row["owner_user_id"] != actor["user_id"]:
        raise NotFound("未找到该独立审标记录")
    if write and row["owner_user_id"] != actor["user_id"]:
        raise NotFound("仅案件创建人可执行写入操作")
    return dict(row)


_UV_TABLE_SKIP_RE = re.compile(r"^表(\d+)（([^）]+)）\s*因单窗表格预算已满未送入核验")
_UV_SEC_SAMPLE_RE = re.compile(r"^章节「([^」]+)」共\s*\d+\s*段，超长抽样省略\s*\d+\s*段")
_UV_SEC_OMIT_RE = re.compile(r"^章节「([^」]+)」因全文超长未送入单窗核验")


def _compact_unverified_items(items: list[str]) -> list[str]:
    """Collapse repetitive mega-bid per-table / per-section truncation notices into concise grouped summaries."""
    if len(items) <= 6:
        return items
    tbl_by_ch: dict[str, list[tuple[int, str]]] = {}
    sampled_secs: list[tuple[str, str]] = []
    omitted_secs: list[tuple[str, str]] = []
    others: list[str] = []

    for msg in items:
        s = str(msg or "").strip()
        if not s:
            continue
        if m := _UV_TABLE_SKIP_RE.match(s):
            tbl_by_ch.setdefault(m.group(2).strip(), []).append((int(m.group(1)), s))
        elif m := _UV_SEC_SAMPLE_RE.match(s):
            sampled_secs.append((m.group(1).strip(), s))
        elif m := _UV_SEC_OMIT_RE.match(s):
            omitted_secs.append((m.group(1).strip(), s))
        else:
            if s not in others:
                others.append(s)

    out: list[str] = list(others)
    for ch, entries in tbl_by_ch.items():
        if len(entries) <= 2:
            for _tid, raw_s in entries:
                if raw_s not in out:
                    out.append(raw_s)
        else:
            tids = sorted(tid for tid, _ in entries)
            out.append(
                f"{ch}（表{tids[0]}～表{tids[-1]} 等共 {len(entries)} 张表）因单窗表格预算已满未送入核验，请对照原件核对"
            )
    if len(sampled_secs) <= 3:
        for _sec, raw_s in sampled_secs:
            if raw_s not in out:
                out.append(raw_s)
    else:
        preview = "、".join(sec for sec, _ in sampled_secs[:4])
        out.append(
            f"长章节抽样省略：共 {len(sampled_secs)} 节（含 {preview} 等）因单窗容量限制抽样省略部分段落，请重点复核长章节细节"
        )
    if len(omitted_secs) <= 3:
        for _sec, raw_s in omitted_secs:
            if raw_s not in out:
                out.append(raw_s)
    else:
        preview = "、".join(sec for sec, _ in omitted_secs[:4])
        out.append(
            f"超长章节未送入单窗：共 {len(omitted_secs)} 节（含 {preview} 等）因全文超长未送入单窗核验，请人工复核"
        )
    return out


def _merge_proof_checks_into_report(
    report: dict[str, Any],
    proof_audit: dict[str, Any],
    wps_result: dict[str, Any] | None = None,
    source_format: str | None = None,
    view: Any = None,
    pdf_page_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Roll zero-library proof & performance OCR checks into the unified checklist and KPI counts."""
    proof_findings = list(proof_audit.get("findings") or [])
    existing_findings = list(report.get("findings") or [])
    gap_notes: dict[str, str] = {}
    base_checks = [dict(item) for item in report.get("checks", [])]
    categories = {c["check_id"]: c.get("category", "") for c in base_checks}

    def _has_risk(check_id: str) -> bool:
        return any(
            f.get("check_id") == check_id and f.get("severity") in {"blocker", "warning"}
            for f in existing_findings + proof_findings
        )

    def _add_gap(check_id: str, title: str, detail: str, note: str, *, ignore_existing_risk: bool = False) -> bool:
        gap_notes[check_id] = note
        if not ignore_existing_risk and _has_risk(check_id):
            return False
        proof_findings.append({
            "check_id": check_id,
            "severity": "warning",
            "title": title,
            "location": "待人工复核",
            "category": categories.get(check_id, "proof_ocr"),
            "snippet": "",
            "suggestion": "请对照招标文件和投标原件核对，自动检查仅供参考。",
            "detail": detail,
        })
        return True

    def _note(summary_text: str, check_id: str) -> str:
        note = gap_notes.get(check_id)
        if not note or note in summary_text:
            return summary_text
        return f"{summary_text}；{note}" if summary_text else note

    ocr = proof_audit.get("ocr") or {}
    ocr_status = str(ocr.get("status") or "").strip()
    ocr_gap = (ocr_status not in {"completed", "no_images"} or bool(ocr.get("failed_count"))
               or bool(ocr.get("budget_exceeded")) or bool(ocr.get("budget_stopped_count")))
    ocr_label = {
        "skipped": "已跳过",
        "unavailable": "不可用",
        "unreachable": "服务不可达",
        "unconfigured": "未配置",
        "completed": "部分页面未识别",
        "failed": "失败",
        "partial": "未完成",
        "incomplete": "未完成",
    }.get(ocr_status, ocr_status or "未提供")
    if ocr_gap:
        ocr_note = "OCR未完成，证明项待人工复核"
        ocr_detail = f"OCR 状态：{ocr_label}，扫描件未完整识别，相关检查待人工复核"
        for cid, label in (
            ("proof_performance_suitability", "业绩"),
            ("proof_qual_and_credit", "证照与信誉"),
            ("proof_personnel_consistency", "人员证书与社保"),
        ):
            _add_gap(cid, f"{label}核验缺少 OCR 覆盖，待人工复核", ocr_detail, ocr_note)

    perf_counts = (proof_audit.get("performance") or {}).get("counts") or {}
    quals = proof_audit.get("qualifications") or []
    credits = proof_audit.get("credit_screenshots") or []
    staff = proof_audit.get("personnel") or []

    perf_total = int(perf_counts.get("total") or 0)
    perf_pass = int(perf_counts.get("preliminary_pass") or 0)
    perf_review = int(perf_counts.get("needs_review") or 0)
    perf_fail = int(perf_counts.get("likely_unqualified") or 0)
    if perf_total > 0:
        perf_summary = f"检出 {perf_total} 项业绩：初筛符合（待核） {perf_pass} · 待核 {perf_review} · 疑似不满足 {perf_fail}"
    else:
        perf_summary = ocr.get("message") or "未在标书中识别到业绩表或业绩扫描件"
    perf_summary = _note(perf_summary, "proof_performance_suitability")

    qual_summary = (
        f"识别到 {len(quals)} 份证照、{len(credits)} 张信誉截图"
        if (quals or credits)
        else (ocr.get("message") or "未识别到证照或信誉截图")
    )
    qual_summary = _note(qual_summary, "proof_qual_and_credit")
    staff_summary = (
        f"核对 {len(staff)} 名关键人员证书与社保证明"
        if staff
        else "未在标书中提取到关键人员表（或待人工核对）"
    )
    staff_summary = _note(staff_summary, "proof_personnel_consistency")

    def _status_for(check_id: str, summary_text: str, label: str) -> dict[str, Any]:
        c_f = [f for f in existing_findings + proof_findings if f.get("check_id") == check_id]
        b = sum(1 for f in c_f if f.get("severity") == "blocker")
        w = sum(1 for f in c_f if f.get("severity") == "warning")
        i = sum(1 for f in c_f if f.get("severity") == "info")
        st = "fail" if b > 0 else ("warning" if w > 0 else "pass")
        return {
            "check_id": check_id,
            "label": label,
            "category": "proof_ocr",
            "status": st,
            "blocker_count": b,
            "warning_count": w,
            "info_count": i,
            "summary": summary_text,
        }

    llm_meta = proof_audit.get("llm_audit") or {}
    body_mod = (llm_meta.get("modules") or {}).get("body_semantics") or {}
    pricing_mod = (llm_meta.get("modules") or {}).get("pricing_audit") or {}
    body_status = str(body_mod.get("status") or "")
    if not body_status and str(llm_meta.get("status") or "") in {"offline", "failed", "skipped"}:
        body_status = str(llm_meta.get("status") or "")
    checks = base_checks.copy()
    # Roll anonymous pricing LLM findings into the unified `pricing_and_arithmetic` check counts & summary.
    pricing_chk = next((c for c in checks if c.get("check_id") == "pricing_and_arithmetic"), None)
    if pricing_chk is not None:
        p_all = [f for f in existing_findings + proof_findings if f.get("check_id") == "pricing_and_arithmetic"]
        pb = sum(1 for f in p_all if f.get("severity") == "blocker")
        pw = sum(1 for f in p_all if f.get("severity") == "warning")
        pi = sum(1 for f in p_all if f.get("severity") == "info")
        pricing_chk["blocker_count"] = pb
        pricing_chk["warning_count"] = pw
        pricing_chk["info_count"] = pi
        pricing_chk["status"] = "fail" if pb > 0 else ("warning" if pw > 0 else "pass")
        pr_st = str(pricing_mod.get("status") or "")
        if pr_st == "completed":
            pr_cnt = int(pricing_mod.get("finding_count") or 0)
            pr_note = (
                f"独立匿名报价专窗检出 {pr_cnt} 项提醒"
                if pr_cnt > 0
                else "独立匿名报价专窗复核未见异常"
            )
            cur_sum = str(pricing_chk.get("summary") or "")
            if not cur_sum or cur_sum == "已交由独立匿名报价专窗核算":
                pricing_chk["summary"] = pr_note
            elif pr_note not in cur_sum:
                pricing_chk["summary"] = f"{cur_sum}；{pr_note}"
        elif pr_st == "failed":
            cur_sum = str(pricing_chk.get("summary") or "")
            pr_note = "匿名报价直审未完成，请人工复核报价表与清单"
            if pr_note not in cur_sum:
                pricing_chk["summary"] = f"{cur_sum}；{pr_note}" if cur_sum else pr_note
    checks.extend([
        _status_for("proof_performance_suitability", perf_summary, "业绩合适性与支撑件核验"),
        _status_for("proof_qual_and_credit", qual_summary, "证照有效期与信誉截图时效"),
        _status_for("proof_personnel_consistency", staff_summary, "人员证书与社保证明一致性"),
    ])
    if body_status == "completed":
        actual_body_cnt = sum(
            1 for f in existing_findings + proof_findings if f.get("check_id") == "ai_body_semantics"
        )
        body_cnt = actual_body_cnt if actual_body_cnt > 0 or not body_mod.get("finding_count") else 0
        dimensions = "跨项目串标、商务矛盾、评分漏项、高风险承诺、填报与表证"
        if body_mod.get("physical_sections_sent"):
            dimensions += "、实页索引"
        if body_mod.get("technical_spec_pages_sent"):
            dimensions += "、技术参数"
        body_sum = body_mod.get("checked_summary") or (
            f"检出 {body_cnt} 项正文语义提醒（{dimensions}）"
            if body_cnt > 0
            else f"已脱敏核查{dimensions}，未见明显异常"
        )
        checks.append(_status_for("ai_body_semantics", body_sum, f"正文内容与条款核验（{dimensions}）"))
    else:
        if body_status == "offline":
            body_sum = "正文语义核验离线未执行，未覆盖项待人工复核"
        elif body_status == "failed":
            body_sum = "正文语义核验失败未完成，未覆盖项待人工复核"
        else:
            body_sum = f"正文语义核验未完成（{body_status or '未提供'}），未覆盖项待人工复核"
        _add_gap(
            "ai_body_semantics",
            "正文语义核验未完成，待人工复核",
            f"正文语义核验状态：{body_status or '未提供'}，正文条款/技术参数未完整覆盖，待人工复核",
            "正文语义核验未完成，未覆盖项待人工复核",
        )
        checks.append(_status_for("ai_body_semantics", body_sum, "正文内容与条款核验"))

    # 按固定的检查 ID 匹配，避免因文案或类别相似把缺口归到另一项。
    def mark_gap(check_id: str, title: str, detail: str, *, ignore_existing_risk: bool = False) -> None:
        note = f"{title}，待人工复核"
        extra_warning = _add_gap(check_id, note, detail, note, ignore_existing_risk=ignore_existing_risk)
        check = next((c for c in base_checks if c.get("check_id") == check_id), None)
        if check is None:
            checks.append(_status_for(check_id, note, title))
            return
        if extra_warning:
            check["warning_count"] = int(check.get("warning_count") or 0) + 1
        if check.get("status") != "fail":
            check["status"] = "warning"
        check["summary"] = _note(str(check.get("summary") or ""), check_id)

    def _has_uncomparable_pricing_finding() -> bool:
        for f in existing_findings + proof_findings:
            if f.get("check_id") != "pricing_and_arithmetic":
                continue
            title = str(f.get("title") or "")
            if "无法比较" in title:
                return True
            if "限价" in title and not any(
                noise in title for noise in ("不一致", "超出", "超过", "大小写")
            ):
                return True
        return False

    unverified_items: list[str] = [
        str(x).strip() for x in (report.get("unverified_items") or []) if str(x or "").strip()
    ]

    def _add_unverified(msg: str) -> None:
        clean = str(msg or "").strip()
        if clean and clean not in unverified_items:
            unverified_items.append(clean)

    pricing = report.get("pricing") or {}
    pricing_llm_completed = str(pricing_mod.get("status") or "") == "completed"
    if "pricing" in report and pricing.get("within_ceiling") is None:
        if not pricing_llm_completed or pricing.get("ceiling_yuan") is not None:
            if not _has_uncomparable_pricing_finding():
                mark_gap(
                    "pricing_and_arithmetic", "报价与限价无法比较",
                    "未取得可比较的报价或招标限价，请核对报价总额、最高限价和计价口径。",
                    ignore_existing_risk=True,
                )
        else:
            _add_unverified(
                "招标文件未检出统一总价最高限价（或属单价/框架招标），未自动执行总价超限价拦截，请人工对照限价规则复核。"
            )

    # Surface OCR candidate-cap drops transparently in the boundary strip (e.g. 500/1940 images on mega-bids)
    dropped_cnt = int(ocr.get("candidates_dropped_count") or 0)
    dropped_buckets = ocr.get("candidates_dropped_by_bucket") if isinstance(ocr.get("candidates_dropped_by_bucket"), dict) else {}
    if dropped_cnt > 0:
        _bucket_cn = {
            "performance": "业绩",
            "personnel": "人员",
            "qualification": "证照",
            "credit": "信誉",
            "technical_spec": "技术参数/检测报告",
            "other": "其他附图",
        }
        bk_parts = [f"{_bucket_cn.get(bk, bk)} {cnt} 张" for bk, cnt in dropped_buckets.items() if cnt]
        bk_note = f"（含 {'、'.join(bk_parts)}）" if bk_parts else ""
        sel_cnt = int(ocr.get("candidates_selected") or 0)
        _add_unverified(
            f"扫描证明图超出单次上限（本次识别 {sel_cnt} 张，另有 {dropped_cnt} 张未识别{bk_note}），请人工复核未识图页。"
        )

    # Surface any genuine input truncation notices from LLM modules into the boundary strip
    for n_txt in llm_meta.get("truncation_notices") or ():
        _add_unverified(str(n_txt))

    unverified_items = _compact_unverified_items(unverified_items)

    wps_info = wps_result or report.get("wps") or {}
    wps_status = wps_info.get("status")
    if (source_format or report.get("source_format")) != "pdf" and (
        wps_result is not None or wps_info
    ) and wps_status != "refreshed":
        if wps_status == "skipped" and wps_info.get("intentional_out_of_scope"):
            _add_unverified(
                "目录页码更新与域校验未在成品审标中执行（已归口至「交标工具」，正式交标前请在交标工具刷新目录或人工核对页码）。"
            )
        else:
            state = {"skipped": "已跳过", "failed": "失败", "unavailable": "不可用"}.get(wps_status, "未完成")
            mark_gap(
                "wps_and_layout", f"WPS 刷域{state}",
                "未能核实目录、页码与域更新情况，请打开文件逐项核对。",
            )

    # Apply Split-Track Arbiter verdicts to local deterministic findings (including duplicate merges & demotions!)
    arb_actions = proof_audit.pop("_arbitration_actions", None)
    if isinstance(arb_actions, dict):
        lp_actions = arb_actions.get("local_pricing_actions") or {}
        lb_actions = arb_actions.get("local_business_actions") or {}
        if lp_actions or lb_actions:
            updated_existing: list[dict[str, Any]] = []
            for f in existing_findings:
                cid = str(f.get("candidate_id") or "")
                action_rec = lp_actions.get(cid) or lb_actions.get(cid)
                if action_rec is None:
                    updated_existing.append(f)
                    continue
                st_act = str(action_rec.get("status") or "")
                if st_act in {"false_positive_dismissed", "passed_check_dropped", "merged_duplicate"}:
                    continue
                nf = dict(f)
                if st_act == "downgraded_info":
                    nf["severity"] = "info"
                elif action_rec.get("final_severity") in {"blocker", "warning", "info"}:
                    nf["severity"] = action_rec["final_severity"]
                for k_field in ("title", "location", "detail", "suggestion"):
                    val = str(action_rec.get(k_field) or "").strip()
                    if val:
                        nf[k_field] = val
                nf["arbiter_verified"] = True
                updated_existing.append(nf)
            existing_findings = updated_existing

    # Strip transient candidate_id tags from findings before persisting/displaying
    for f in existing_findings:
        f.pop("candidate_id", None)

    all_findings = enrich_findings_with_document_locators(
        existing_findings + proof_findings,
        view,
        pdf_page_map=pdf_page_map,
    )
    # Recompute check counts & statuses cleanly from final arbitrated findings so check cards never drift!
    for chk in checks:
        cid_chk = chk.get("check_id")
        if not cid_chk:
            continue
        c_f = [f for f in all_findings if f.get("check_id") == cid_chk]
        cb = sum(1 for f in c_f if f.get("severity") == "blocker")
        cw = sum(1 for f in c_f if f.get("severity") == "warning")
        ci = sum(1 for f in c_f if f.get("severity") == "info")
        chk["blocker_count"] = cb
        chk["warning_count"] = cw
        chk["info_count"] = ci
        if cb > 0:
            chk["status"] = "fail"
        elif cw > 0:
            chk["status"] = "warning"
        elif chk.get("status") in {"fail", "warning", "pass"}:
            chk["status"] = "pass"
        # Refresh stale local rule summaries when Arbiters overturned/dismissed local alerts
        if isinstance(arb_actions, dict):
            if cid_chk == "pricing_and_arithmetic" and (arb_actions.get("local_pricing_actions") or {}):
                local_rem = [f for f in c_f if f.get("source") != "anonymous_pricing_llm"]
                llm_rem = [f for f in c_f if f.get("source") == "anonymous_pricing_llm"]
                parts_pr: list[str] = []
                if local_rem:
                    parts_pr.append(f"本地规则保留 {len(local_rem)} 项报价/算术异常")
                else:
                    parts_pr.append("本地报价/算术核验未见实质异常（已排除误报）")
                if llm_rem:
                    parts_pr.append(f"匿名报价直审检出 {len(llm_rem)} 项提醒")
                elif str(pricing_mod.get("status") or "") == "completed":
                    parts_pr.append("已完成匿名完整报价直审复核")
                chk["summary"] = "；".join(parts_pr)
            elif cid_chk == "wps_and_layout" and (arb_actions.get("local_business_actions") or {}):
                if cb == 0 and cw == 0 and ci == 0:
                    chk["summary"] = "版面与嵌入图核验未见阻断或预警"
                else:
                    chk["summary"] = f"检出 {cb} 项排版阻断、{cw + ci} 项提醒"
            elif cid_chk == "placeholders_and_refs" and (arb_actions.get("local_business_actions") or {}):
                if cb == 0 and cw == 0 and ci == 0:
                    chk["summary"] = "无未渲染标记、无模板占位词、无漏填日期槽（已复核合并）"
                else:
                    chk["summary"] = f"保留 {cb} 处硬性占位/域错、{cw + ci} 处待核空槽"
            elif cid_chk == "dates_and_deadline" and (arb_actions.get("local_business_actions") or {}):
                if cb == 0 and cw == 0 and ci == 0:
                    chk["summary"] = "落款与截止日期逻辑核验已复核合并（详见正文语义或未见异常）"
                else:
                    chk["summary"] = f"保留 {cb + cw + ci} 项日期逻辑异常"

    blocker = sum(1 for f in all_findings if f.get("severity") == "blocker")
    warning = sum(1 for f in all_findings if f.get("severity") == "warning")
    info = sum(1 for f in all_findings if f.get("severity") == "info")
    overall = "fail" if blocker > 0 else ("warning" if warning > 0 else "pass")

    merged = dict(report)
    merged["overall_status"] = overall
    merged["checks"] = checks
    merged["findings"] = all_findings
    merged["unverified_items"] = unverified_items
    if isinstance(arb_actions, dict):
        merged["arbitration"] = {
            "evidence_recheck": arb_actions.get("evidence_recheck") or {},
            "business_arbiter": arb_actions.get("business_arbiter") or {},
            "pricing_arbiter": arb_actions.get("pricing_arbiter") or {},
            "local_pricing_overturned": [
                {"id": k, "title": v.get("orig_title", ""), "rationale": v.get("rationale", "")}
                for k, v in (arb_actions.get("local_pricing_actions") or {}).items()
                if v.get("status") in {"false_positive_dismissed", "passed_check_dropped", "merged_duplicate"}
            ],
            "local_business_dismissed": [
                {"id": k, "title": v.get("orig_title", "")}
                for k, v in (arb_actions.get("local_business_actions") or {}).items()
                if v.get("status") == "false_positive_dismissed"
            ],
        }
    merged["counts"] = {
        "blocker": blocker,
        "warning": warning,
        "info": info,
        "checks_total": len(checks),
        "checks_passed": sum(1 for c in checks if c.get("status") == "pass"),
    }
    return merged


def _append_manual_conflict_warnings(
    report: dict[str, Any],
    *,
    ceiling_wan: Decimal | None,
    tender_criteria: dict[str, Any] | None,
    bid_deadline: date | None,
    ceiling_label: str = "经办本次手填",
    deadline_label: str = "经办本次手填",
) -> list[dict[str, Any]]:
    """Warn when manual ceiling/deadline differs from values recognized in the tender criteria."""
    findings = report.setdefault("findings", [])
    checks = report.get("checks") or []
    criteria = tender_criteria if isinstance(tender_criteria, dict) else {}
    added: list[dict[str, Any]] = []

    def _parse_decimal(value: Any) -> Decimal | None:
        if value is None or value == "":
            return None
        try:
            return Decimal(str(value))
        except Exception:
            return None

    def _add_warning(
        check_id: str,
        title: str,
        location: str,
        detail: str,
        suggestion: str,
        summary_suffix: str,
    ) -> None:
        chk = next((c for c in checks if c.get("check_id") == check_id), None)
        finding = {
            "check_id": check_id,
            "category": (chk.get("category") or "") if chk else "",
            "source": "manual_conflict_warning",
            "severity": "warning",
            "title": title,
            "location": location,
            "detail": detail,
            "snippet": "",
            "suggestion": suggestion,
        }
        findings.append(finding)
        added.append(finding)
        if chk is not None:
            chk["warning_count"] = int(chk.get("warning_count") or 0) + 1
            if chk.get("status") != "fail":
                chk["status"] = "warning"
            old_summary = str(chk.get("summary") or "")
            if summary_suffix not in old_summary:
                chk["summary"] = f"{old_summary}；{summary_suffix}" if old_summary else summary_suffix

    manual_ceiling_yuan = (
        (ceiling_wan * Decimal(10_000)).quantize(Decimal("0.01"))
        if ceiling_wan is not None and ceiling_wan > 0
        else None
    ) if ceiling_wan is not None else None
    tender_ceiling_yuan: Decimal | None = None
    raw_tender_yuan = _parse_decimal(criteria.get("ceiling_yuan"))
    if raw_tender_yuan is not None and raw_tender_yuan > 0:
        tender_ceiling_yuan = raw_tender_yuan.quantize(Decimal("0.01"))
    else:
        raw_tender_wan = _parse_decimal(criteria.get("ceiling_wan"))
        if raw_tender_wan is not None and raw_tender_wan > 0:
            tender_ceiling_yuan = (raw_tender_wan * Decimal(10_000)).quantize(Decimal("0.01"))
    if (
        ceiling_wan is not None
        and manual_ceiling_yuan is not None
        and tender_ceiling_yuan is not None
        and abs(manual_ceiling_yuan - tender_ceiling_yuan) >= Decimal("0.01")
    ):
        diff_yuan = abs(manual_ceiling_yuan - tender_ceiling_yuan)
        inherited_ceiling = ceiling_label == "沿用上版手填"
        ceiling_title = (
            "沿用上版手填最高限价与招标文件识别值不一致，已按上版手填值核算"
            if inherited_ceiling
            else "手填最高限价与招标文件识别值不一致，已按手填值核算"
        )
        ceiling_detail_lead = (
            "沿用上版手填最高限价与招标文件识别值不一致："
            if inherited_ceiling
            else ""
        )
        _add_warning(
            "pricing_and_arithmetic",
            ceiling_title,
            "报价 / 最高限价",
            f"{ceiling_detail_lead}{ceiling_label}最高限价为 {manual_ceiling_yuan:,.2f} 元，招标文件自动识别值为 {tender_ceiling_yuan:,.2f} 元，"
            f"两者差额 {diff_yuan:,.2f} 元；当前已按{'上版手填值' if inherited_ceiling else '手填值'}核算，"
            "请人工核对招标原件与补遗文件中的最高限价。",
            "对照招标原件及补遗文件核实最高限价，确认后重新核验报价与限价口径。",
            "沿用上版手填最高限价与招标识别值不一致，待人工核对"
            if inherited_ceiling
            else "手填最高限价与招标识别值不一致，待人工核对",
        )

    if bid_deadline is not None:
        tender_deadline: date | None = None
        raw_deadline = criteria.get("bid_deadline")
        if raw_deadline:
            try:
                tender_deadline = date.fromisoformat(str(raw_deadline)[:10])
            except ValueError:
                tender_deadline = None
        if tender_deadline is not None and tender_deadline != bid_deadline:
            inherited_deadline = deadline_label == "沿用上版手填"
            deadline_title = (
                "沿用上版手填投标截止日期与招标文件识别值不一致，已按上版手填日期核算"
                if inherited_deadline
                else "手填投标截止日期与招标文件识别值不一致，已按手填日期核算"
            )
            deadline_detail_lead = (
                "沿用上版手填投标截止日期与招标文件识别值不一致："
                if inherited_deadline
                else ""
            )
            _add_warning(
                "dates_and_deadline",
                deadline_title,
                "投标截止日 / 开标时间",
                f"{deadline_detail_lead}{deadline_label}投标截止日期为 {bid_deadline.isoformat()}，招标文件自动识别值为 {tender_deadline.isoformat()}；"
                f"当前已按{'上版手填日期' if inherited_deadline else '手填日期'}核算，"
                "请人工核对招标原件与补遗文件中的投标截止时间。",
                "对照招标原件及补遗文件核实投标截止日期，确认后更新相关时效核验基准。",
                "沿用上版手填投标截止日与招标识别值不一致，待人工核对"
                if inherited_deadline
                else "手填投标截止日与招标识别值不一致，待人工核对",
            )

    if added:
        blocker = sum(1 for f in findings if f.get("severity") == "blocker")
        warning = sum(1 for f in findings if f.get("severity") == "warning")
        info = sum(1 for f in findings if f.get("severity") == "info")
        report["overall_status"] = "fail" if blocker > 0 else ("warning" if warning > 0 else "pass")
        counts = dict(report.get("counts") or {})
        counts.update({
            "blocker": blocker,
            "warning": warning,
            "info": info,
            "checks_total": len(checks),
            "checks_passed": sum(1 for c in checks if c.get("status") == "pass"),
        })
        report["counts"] = counts
    return added


_VERSION_TENDER_SNAPSHOT_KEY = "_version_tender_snapshot"
_PRIVATE_TENDER_KEYS = {"storage_key", "full_text", "full_tender_text", "tender_full_text"}


def _sanitize_public_tender_value(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if ks.startswith("_") or ks in _PRIVATE_TENDER_KEYS:
                continue
            out[k] = _sanitize_public_tender_value(v)
        return out
    if isinstance(value, list):
        return [_sanitize_public_tender_value(v) for v in value]
    return value


def _public_report_json(row: dict) -> dict[str, Any]:
    report = row.get("report_json")
    if not isinstance(report, dict):
        return {}
    return {k: v for k, v in report.items() if k != _VERSION_TENDER_SNAPSHOT_KEY}


def _version_tender_snapshot(row: dict) -> dict[str, Any] | None:
    report = row.get("report_json") if isinstance(row, dict) else None
    if not isinstance(report, dict):
        return None
    snap = report.get(_VERSION_TENDER_SNAPSHOT_KEY)
    return snap if isinstance(snap, dict) else None


def _coerce_decimal(value: Any) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        dec = Decimal(str(value))
    except Exception:
        return None
    return dec if dec.is_finite() else None


def _coerce_date_value(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _manual_ceiling_snapshot_value(value: Any) -> str | None:
    dec = _coerce_decimal(value)
    if dec is None:
        return None
    return str(dec.quantize(Decimal("0.000001")))


def _public_ceiling_wan(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def _is_manual_source(source: Any) -> bool:
    text = str(source or "").strip()
    return text.startswith("经办") or text.startswith("沿用")


def _public_ceiling_yuan(value: Any) -> float | None:
    dec = _coerce_decimal(value)
    if dec is None or dec <= 0:
        return None
    return float(dec)


def _ceiling_yuan_from_wan(value: Any) -> float | None:
    dec = _coerce_decimal(value)
    if dec is None or dec <= 0:
        return None
    return float((dec * Decimal(10_000)).quantize(Decimal("0.01")))


def _stringify_ceiling_yuan(value: Any) -> str | None:
    if value is None or value == "":
        return None
    dec = _coerce_decimal(value)
    if dec is not None:
        return format(dec, "f")
    return str(value)


def _report_precision_values(report: dict[str, Any] | None) -> tuple[Any, str, Any, str]:
    source_report = report if isinstance(report, dict) else {}
    pricing = source_report.get("pricing") if isinstance(source_report.get("pricing"), dict) else {}
    context = source_report.get("context") if isinstance(source_report.get("context"), dict) else {}
    ceiling_yuan_raw = pricing.get("ceiling_yuan")
    if ceiling_yuan_raw is None:
        ceiling_yuan_raw = context.get("ceiling_yuan")
    if ceiling_yuan_raw is None:
        ceiling_yuan_raw = source_report.get("ceiling_yuan")
    ceiling_source = str(
        pricing.get("ceiling_source")
        or context.get("ceiling_source")
        or source_report.get("ceiling_source")
        or ""
    )
    bid_deadline_raw = context.get("bid_deadline")
    if bid_deadline_raw is None:
        bid_deadline_raw = pricing.get("bid_deadline")
    if bid_deadline_raw is None:
        bid_deadline_raw = source_report.get("bid_deadline")
    bid_deadline_source = str(
        context.get("bid_deadline_source")
        or pricing.get("bid_deadline_source")
        or source_report.get("bid_deadline_source")
        or ""
    )
    return ceiling_yuan_raw, ceiling_source, bid_deadline_raw, bid_deadline_source


def _audit_precision_fields(row: dict) -> dict[str, Any]:
    report = row.get("report_json") if isinstance(row, dict) else None
    if isinstance(report, str):
        try:
            report = json.loads(report)
        except Exception:
            report = {}
    if not isinstance(report, dict):
        report = {}
    pricing = report.get("pricing") if isinstance(report.get("pricing"), dict) else {}
    context = report.get("context") if isinstance(report.get("context"), dict) else {}
    snap = _version_tender_snapshot({**row, "report_json": report}) if isinstance(row, dict) else None
    snap = snap or {}
    ceiling_yuan_raw = pricing.get("ceiling_yuan")
    if ceiling_yuan_raw is None:
        ceiling_yuan_raw = context.get("ceiling_yuan")
    if ceiling_yuan_raw is None:
        ceiling_yuan_raw = snap.get("ceiling_yuan")
    ceiling_source = str(
        pricing.get("ceiling_source")
        or context.get("ceiling_source")
        or snap.get("ceiling_source")
        or report.get("ceiling_source")
        or ""
    )
    bid_deadline_source = str(
        context.get("bid_deadline_source")
        or pricing.get("bid_deadline_source")
        or snap.get("bid_deadline_source")
        or report.get("bid_deadline_source")
        or ""
    )
    return {
        "ceiling_yuan": _public_ceiling_yuan(ceiling_yuan_raw),
        "ceiling_source": ceiling_source,
        "bid_deadline_source": bid_deadline_source,
        "ceiling_is_manual": bool(snap.get("manual_ceiling_wan")) or _is_manual_source(ceiling_source),
        "bid_deadline_is_manual": bool(snap.get("manual_bid_deadline")) or _is_manual_source(bid_deadline_source),
    }


def _build_snapshot_precision_fields(
    report: dict[str, Any] | None,
    *,
    eff_ceiling_wan: Any,
    eff_deadline: date | None,
    manual_ceiling_wan: str | None,
    manual_bid_deadline: str | None,
    ceiling_source_fallback: str = "",
    deadline_source_fallback: str = "",
) -> dict[str, Any]:
    ceiling_yuan_raw, ceiling_source, bid_deadline_raw, bid_deadline_source = _report_precision_values(report)
    if ceiling_yuan_raw is None or ceiling_yuan_raw == "":
        dec = _coerce_decimal(eff_ceiling_wan)
        if dec is not None and dec > 0:
            ceiling_yuan_raw = (dec * Decimal(10_000)).quantize(Decimal("0.01"))
    if not ceiling_source:
        ceiling_source = ceiling_source_fallback
    if (bid_deadline_raw is None or bid_deadline_raw == "") and eff_deadline is not None:
        bid_deadline_raw = eff_deadline
    if not bid_deadline_source:
        bid_deadline_source = deadline_source_fallback
    if isinstance(bid_deadline_raw, datetime):
        bid_deadline_text = bid_deadline_raw.date().isoformat()
    elif isinstance(bid_deadline_raw, date):
        bid_deadline_text = bid_deadline_raw.isoformat()
    elif bid_deadline_raw is None or bid_deadline_raw == "":
        bid_deadline_text = None
    else:
        bid_deadline_text = str(bid_deadline_raw)
    return {
        "manual_ceiling_wan": manual_ceiling_wan,
        "manual_bid_deadline": manual_bid_deadline,
        "ceiling_yuan": _stringify_ceiling_yuan(ceiling_yuan_raw),
        "ceiling_source": str(ceiling_source or ""),
        "bid_deadline": bid_deadline_text,
        "bid_deadline_source": str(bid_deadline_source or ""),
    }


def _parse_previous_manual_inputs(
    prev_audit: dict | None,
    case_row: dict,
) -> tuple[Decimal | None, date | None]:
    if not isinstance(prev_audit, dict):
        return None, None
    prev_row = dict(prev_audit)
    prev_report = prev_row.get("report_json")
    if isinstance(prev_report, str):
        try:
            prev_report = json.loads(prev_report)
        except Exception:
            prev_report = {}
        prev_row["report_json"] = prev_report
    if not isinstance(prev_report, dict):
        prev_report = {}
    prev_pricing = prev_report.get("pricing") if isinstance(prev_report.get("pricing"), dict) else {}
    prev_context = prev_report.get("context") if isinstance(prev_report.get("context"), dict) else {}
    snap = _version_tender_snapshot(prev_row)
    criteria = (
        snap.get("tender_criteria")
        if snap is not None and isinstance(snap.get("tender_criteria"), dict)
        else (
            case_row.get("tender_criteria_json")
            if isinstance(case_row.get("tender_criteria_json"), dict)
            else {}
        )
    )
    raw_case_ceiling = _coerce_decimal(case_row.get("ceiling_wan"))
    prev_manual_ceiling: Decimal | None = None
    if snap is not None and "manual_ceiling_wan" in snap:
        prev_manual_ceiling = _coerce_decimal(snap.get("manual_ceiling_wan"))
    elif raw_case_ceiling is not None and raw_case_ceiling > 0:
        ceiling_source = str(
            prev_pricing.get("ceiling_source") or prev_context.get("ceiling_source") or ""
        ).strip()
        tender_has_ceiling = bool(
            criteria.get("ceiling_yuan")
            or criteria.get("ceiling_wan")
            or prev_pricing.get("ceiling_yuan")
        )
        if ceiling_source.startswith(("经办", "沿用")):
            prev_manual_ceiling = raw_case_ceiling
        elif "招标" in ceiling_source:
            prev_manual_ceiling = None
        elif not tender_has_ceiling:
            prev_manual_ceiling = raw_case_ceiling

    raw_case_deadline = _coerce_date_value(case_row.get("bid_deadline_date"))
    prev_manual_deadline: date | None = None
    if snap is not None and "manual_bid_deadline" in snap:
        prev_manual_deadline = _coerce_date_value(snap.get("manual_bid_deadline"))
    elif raw_case_deadline is not None:
        deadline_source = str(
            prev_context.get("bid_deadline_source") or prev_pricing.get("bid_deadline_source") or ""
        ).strip()
        tender_has_deadline = bool(criteria.get("bid_deadline") or prev_context.get("bid_deadline"))
        if deadline_source.startswith(("经办", "沿用")):
            prev_manual_deadline = raw_case_deadline
        elif "招标" in deadline_source:
            prev_manual_deadline = None
        elif not tender_has_deadline:
            prev_manual_deadline = raw_case_deadline
    return prev_manual_ceiling, prev_manual_deadline


def _build_version_tender_snapshot(
    *,
    tender_criteria: dict[str, Any] | None,
    tender_filename: str | None,
    tender_storage_key: str | None,
    tender_sha256: str | None,
    tender_size_bytes: int | None,
    company_name_hint: str | None,
    manual_ceiling_wan: str | None = None,
    manual_bid_deadline: str | None = None,
    ceiling_yuan: str | None = None,
    ceiling_source: str = "",
    bid_deadline: str | None = None,
    bid_deadline_source: str = "",
) -> dict[str, Any]:
    criteria = dict(tender_criteria) if isinstance(tender_criteria, dict) else {}
    tfiles = criteria.get("tender_files") if isinstance(criteria.get("tender_files"), list) else []
    return {
        "schema": 1,
        "has_tender": bool(tender_storage_key or tender_filename or tfiles),
        "tender_filename": tender_filename,
        "tender_storage_key": tender_storage_key,
        "tender_sha256": tender_sha256,
        "tender_size_bytes": int(tender_size_bytes) if tender_size_bytes is not None else None,
        "tender_criteria": criteria,
        "company_name_hint": str(company_name_hint or ""),
        "manual_ceiling_wan": manual_ceiling_wan,
        "manual_bid_deadline": manual_bid_deadline,
        "ceiling_yuan": ceiling_yuan,
        "ceiling_source": ceiling_source,
        "bid_deadline": bid_deadline,
        "bid_deadline_source": bid_deadline_source,
    }


def _resolve_frozen_tender(
    row: dict,
    case_row: dict,
    *,
    is_latest: bool,
) -> dict[str, Any]:
    """Return the tender context frozen for one audit version; old ambiguous rows fail closed."""
    snap = _version_tender_snapshot(row)
    if snap is not None:
        criteria = snap.get("tender_criteria") if isinstance(snap.get("tender_criteria"), dict) else {}
        tfiles = criteria.get("tender_files") if isinstance(criteria.get("tender_files"), list) else []
        tkey = snap.get("tender_storage_key")
        fname = snap.get("tender_filename")
        has_tender = (
            bool(snap.get("has_tender"))
            if "has_tender" in snap
            else bool(tkey or fname or tfiles)
        )
        return {
            "has_snapshot": True,
            "has_tender": has_tender,
            "tender_filename": fname,
            "tender_storage_key": tkey,
            "tender_sha256": snap.get("tender_sha256"),
            "tender_size_bytes": snap.get("tender_size_bytes"),
            "tender_criteria": criteria,
            "company_name_hint": str(snap.get("company_name_hint") or ""),
        }
    if is_latest:
        criteria = case_row.get("tender_criteria_json") if isinstance(case_row.get("tender_criteria_json"), dict) else {}
        tfiles = criteria.get("tender_files") if isinstance(criteria.get("tender_files"), list) else []
        tkey = case_row.get("tender_storage_key")
        fname = case_row.get("tender_filename")
        return {
            "has_snapshot": False,
            "has_tender": bool(tkey or tfiles),
            "tender_filename": fname,
            "tender_storage_key": tkey,
            "tender_sha256": case_row.get("tender_sha256"),
            "tender_size_bytes": case_row.get("tender_size_bytes"),
            "tender_criteria": criteria,
            "company_name_hint": str(case_row.get("company_name_hint") or ""),
        }
    return {
        "has_snapshot": False,
        "has_tender": False,
        "tender_filename": None,
        "tender_storage_key": None,
        "tender_sha256": None,
        "tender_size_bytes": None,
        "tender_criteria": {},
        "company_name_hint": "",
    }


def _public_tender_file_entries(
    criteria: dict | None,
    *,
    tender_storage_key: str | None,
    tender_filename: str | None,
    tender_size_bytes: int,
) -> list[dict[str, Any]]:
    raw_tfiles = (criteria or {}).get("tender_files") if isinstance(criteria, dict) else []
    entries: list[dict[str, Any]] = []
    for tf in raw_tfiles if isinstance(raw_tfiles, list) else []:
        if not isinstance(tf, dict) or not tf.get("filename"):
            continue
        entries.append({
            "file_id": str(tf.get("file_id") or ""),
            "filename": str(tf.get("filename") or ""),
            "role": "main" if tf.get("role") == "main" else "attachment",
            "format": str(tf.get("format") or "pdf"),
            "size_bytes": int(tf.get("size_bytes") or 0),
            "pages": int(tf.get("pages") or 0),
            "ocr_pages": int(tf.get("ocr_pages") or 0),
        })
    if not entries and tender_storage_key and tender_filename:
        fname = str(tender_filename)
        ext = Path(fname).suffix.lower().lstrip(".") or "pdf"
        entries.append({
            "file_id": "primary",
            "filename": fname,
            "role": "main",
            "format": ext,
            "size_bytes": int(tender_size_bytes or 0),
            "pages": 0,
            "ocr_pages": 0,
        })
    return entries


def _apply_frozen_tender_context(summary: dict[str, Any], ctx: dict[str, Any], row: dict) -> None:
    criteria = _public_tender_criteria(ctx.get("tender_criteria"))
    entries = _public_tender_file_entries(
        ctx.get("tender_criteria"),
        tender_storage_key=ctx.get("tender_storage_key") if ctx.get("has_tender") else None,
        tender_filename=ctx.get("tender_filename"),
        tender_size_bytes=int(ctx.get("tender_size_bytes") or 0),
    )
    summary["tender_filename"] = ctx.get("tender_filename")
    summary["has_tender"] = bool(ctx.get("has_tender"))
    summary["tender_file_count"] = len(entries)
    summary["tender_files"] = entries
    summary["company_name_hint"] = ctx.get("company_name_hint") or ""
    summary["tender_criteria"] = criteria
    summary["tender_code"] = criteria.get("tender_code")
    summary["has_performance_req"] = bool((criteria.get("performance_requirements") or {}).get("has_requirement"))
    raw_ceiling_wan = (
        row["ceiling_wan"] if row.get("ceiling_wan") is not None else criteria.get("ceiling_wan")
    )
    summary["ceiling_wan"] = _public_ceiling_wan(raw_ceiling_wan)
    summary["bid_deadline_date"] = (
        row["bid_deadline_date"].isoformat() if row.get("bid_deadline_date") else criteria.get("bid_deadline")
    )
    precision_fields = _audit_precision_fields(row)
    if precision_fields["ceiling_yuan"] is None:
        precision_fields["ceiling_yuan"] = _ceiling_yuan_from_wan(raw_ceiling_wan)
    summary.update(precision_fields)


def _serialize_audit_version(row: dict, *, include_detail: bool = False) -> dict[str, Any]:
    orig_name = str(row["original_filename"] or "")
    src_key = str(row["source_storage_key"] or "")
    source_format = "pdf" if (orig_name.lower().endswith(".pdf") or src_key.lower().endswith(".pdf")) else "docx"
    proof_audit = row.get("proof_audit_json") if isinstance(row.get("proof_audit_json"), dict) else {}
    perf_counts = ((proof_audit.get("performance") or {}).get("counts") or {}) if proof_audit else {}
    ocr_meta = (proof_audit.get("ocr") or {}) if proof_audit else {}
    ai_review = row.get("ai_review_json") if isinstance(row.get("ai_review_json"), dict) else None
    ai_counts = (ai_review.get("counts") or {}) if ai_review else {}
    ai_billing = (ai_review.get("billing_cny") or {}) if ai_review else {}

    item: dict[str, Any] = {
        "audit_id": row["audit_id"],
        "case_id": row["case_id"],
        "version_no": int(row["version_no"]),
        "uploaded_by": row["uploaded_by"],
        "original_filename": orig_name,
        "source_format": source_format,
        "source_sha256": row["source_sha256"],
        "source_size_bytes": int(row["source_size_bytes"]),
        "has_refreshed_docx": bool(row.get("refreshed_docx_key")),
        "refreshed_docx_bytes": int(row["refreshed_docx_bytes"]) if row.get("refreshed_docx_bytes") else None,
        "has_refreshed_pdf": bool(row.get("refreshed_pdf_key")),
        "refreshed_pdf_bytes": int(row["refreshed_pdf_bytes"]) if row.get("refreshed_pdf_bytes") else None,
        "wps_status": row["wps_status"],
        "wps_error_reason": row.get("wps_error_reason"),
        "page_count": row.get("page_count"),
        "toc_entry_count": row.get("toc_entry_count"),
        "overall_status": row["overall_status"],
        "blocker_count": int(row["blocker_count"]),
        "warning_count": int(row["warning_count"]),
        "info_count": int(row["info_count"]),
        "ceiling_wan": _public_ceiling_wan(row["ceiling_wan"]) if row.get("ceiling_wan") is not None else None,
        "bid_deadline_date": row["bid_deadline_date"].isoformat() if row.get("bid_deadline_date") else None,
        "notes": row.get("notes") or "",
        "ocr_status": ocr_meta.get("status") or "skipped",
        "ocr_recognized_count": int(ocr_meta.get("recognized_count") or 0),
        "perf_total": int(perf_counts.get("total") or 0),
        "perf_pass": int(perf_counts.get("preliminary_pass") or 0),
        "perf_review": int(perf_counts.get("needs_review") or 0),
        "perf_unqualified": int(perf_counts.get("likely_unqualified") or 0),
        "has_ai_review": bool(ai_review),
        "ai_review_risk_level": ai_review.get("risk_level") if ai_review else None,
        "ai_review_finding_count": int(ai_counts.get("total") or 0) if ai_review else None,
        "ai_review_cost_cny": ai_billing.get("actual_cost_cny") if ai_review else None,
        "ai_reviewed_at": ai_review.get("reviewed_at") if ai_review else None,
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
    }
    precision_fields = _audit_precision_fields(row)
    if precision_fields["ceiling_yuan"] is None and row.get("ceiling_wan") is not None:
        precision_fields["ceiling_yuan"] = _ceiling_yuan_from_wan(row.get("ceiling_wan"))
    item.update(precision_fields)
    if include_detail:
        item["report"] = _public_report_json(row)
        item["proof_audit"] = proof_audit
        item["ai_review"] = ai_review
    return item


def _public_tender_criteria(criteria: dict | None) -> dict[str, Any]:
    """Strip internal-only keys (e.g. `_per_file_texts`, `storage_key`) before returning criteria to clients."""
    if not isinstance(criteria, dict):
        return {}
    return _sanitize_public_tender_value(criteria)


def _estimate_harvestable_counts(proof_audit_json: Any) -> tuple[int, int]:
    """Pure, IO-free estimate of (total_count, recommended_count) harvestable proof items."""
    proof = proof_audit_json if isinstance(proof_audit_json, dict) else {}
    ocr_raw = proof.get("ocr")
    ocr = ocr_raw if isinstance(ocr_raw, dict) else {}
    ocr_completed = str(ocr.get("status") or "") == "completed"
    total = 0
    recommended = 0
    quals = proof.get("qualifications")
    if isinstance(quals, list):
        for q in quals:
            if not isinstance(q, dict) or not str(q.get("doc_label") or "").strip():
                continue
            total += 1
            status = str(q.get("status") or "")
            if status == "pass" or (status == "unknown" and ocr_completed):
                recommended += 1
    perf_raw = proof.get("performance")
    perf = perf_raw if isinstance(perf_raw, dict) else {}
    perf_items = perf.get("items")
    if isinstance(perf_items, list):
        for pf in perf_items:
            if not isinstance(pf, dict) or not str(pf.get("title") or "").strip():
                continue
            total += 1
            if str(pf.get("verdict") or "") == "preliminary_pass":
                recommended += 1
    persons = proof.get("personnel")
    if isinstance(persons, list):
        for ps in persons:
            if not isinstance(ps, dict) or not str(ps.get("name") or "").strip():
                continue
            total += 1
            status = str(ps.get("status") or "")
            if status != "fail" and not (status == "unknown" and not ocr_completed):
                recommended += 1
    return total, recommended


def _serialize_case_summary(
    case_row: dict,
    latest_audit: dict | None = None,
    owner_username: str | None = None,
    harvest_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    criteria = case_row.get("tender_criteria_json") if isinstance(case_row.get("tender_criteria_json"), dict) else {}
    perf_req = criteria.get("performance_requirements") or {}
    raw_tfiles = criteria.get("tender_files") if isinstance(criteria.get("tender_files"), list) else []
    tender_files_public: list[dict[str, Any]] = []
    for tf in raw_tfiles:
        if not isinstance(tf, dict) or not tf.get("filename"):
            continue
        tender_files_public.append({
            "file_id": str(tf.get("file_id") or ""),
            "filename": str(tf.get("filename") or ""),
            "role": "main" if tf.get("role") == "main" else "attachment",
            "format": str(tf.get("format") or "pdf"),
            "size_bytes": int(tf.get("size_bytes") or 0),
            "pages": int(tf.get("pages") or 0),
            "ocr_pages": int(tf.get("ocr_pages") or 0),
        })
    if not tender_files_public and case_row.get("tender_storage_key") and case_row.get("tender_filename"):
        fname = str(case_row["tender_filename"])
        ext = Path(fname).suffix.lower().lstrip(".") or "pdf"
        tender_files_public.append({
            "file_id": "primary",
            "filename": fname,
            "role": "main",
            "format": ext,
            "size_bytes": int(case_row.get("tender_size_bytes") or 0),
            "pages": 0,
            "ocr_pages": 0,
        })
    raw_ceiling_wan = (
        case_row["ceiling_wan"] if case_row.get("ceiling_wan") is not None else criteria.get("ceiling_wan")
    )
    summary_precision = _audit_precision_fields(latest_audit or {})
    if summary_precision["ceiling_yuan"] is None:
        summary_precision["ceiling_yuan"] = _ceiling_yuan_from_wan(raw_ceiling_wan)
    out: dict[str, Any] = {
        "case_id": case_row["case_id"],
        "owner_user_id": case_row["owner_user_id"],
        "owner_username": owner_username or case_row.get("owner_username") or "",
        "title": case_row["title"],
        "tender_filename": case_row.get("tender_filename"),
        "has_tender": bool(case_row.get("tender_storage_key") or tender_files_public),
        "tender_file_count": len(tender_files_public),
        "tender_files": tender_files_public,
        "company_name_hint": case_row.get("company_name_hint") or "",
        "ceiling_wan": _public_ceiling_wan(raw_ceiling_wan),
        "bid_deadline_date": (
            case_row["bid_deadline_date"].isoformat()
            if case_row.get("bid_deadline_date")
            else criteria.get("bid_deadline")
        ),
        "tender_code": criteria.get("tender_code"),
        "has_performance_req": bool(perf_req.get("has_requirement")),
        "created_at": case_row["created_at"].isoformat() if case_row.get("created_at") else None,
        "updated_at": case_row["updated_at"].isoformat() if case_row.get("updated_at") else None,
        "version_count": int(case_row.get("version_count") or (latest_audit["version_no"] if latest_audit else 0)),
        "latest_audit": _serialize_audit_version(latest_audit, include_detail=False) if latest_audit else None,
        **summary_precision,
    }
    if harvest_info is None:
        h_total, h_rec = _estimate_harvestable_counts(
            latest_audit.get("proof_audit_json") if latest_audit else None
        )
        harvest_info = {
            "harvest_status": "empty" if h_total == 0 else "none",
            "harvested_material_count": 0,
            "harvestable_total_count": h_total,
            "harvestable_recommended_count": h_rec,
            "harvested_via_same_source": False,
        }
    out["harvest_status"] = harvest_info.get("harvest_status") or (
        "empty" if not harvest_info.get("harvestable_total_count") else "none"
    )
    out["harvested_material_count"] = int(harvest_info.get("harvested_material_count") or 0)
    out["harvestable_total_count"] = int(harvest_info.get("harvestable_total_count") or 0)
    out["harvestable_recommended_count"] = int(harvest_info.get("harvestable_recommended_count") or 0)
    out["harvested_via_same_source"] = bool(harvest_info.get("harvested_via_same_source"))
    return out


_SIG_DATE_YMD_RE = re.compile(r"(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*日?")


def _infer_bid_signature_reference_date(view) -> date | None:
    """When tender lacks bid_deadline, detect the bid's own cover/signature date so archived bids aren't judged against today."""
    if view is None:
        return None
    today = date.today()
    found: list[date] = []
    for p in list(getattr(view, "paragraphs", ()))[:80]:
        txt = str(getattr(p, "text", "") or "").strip()
        if not txt or len(txt) > 90:
            continue
        ch = str(getattr(p, "chapter", "") or "")
        is_sig_ctx = (
            any(k in ch for k in ("封面", "前置", "投标函", "响应函", "报价函", "授权", "承诺", "资格"))
            or any(k in txt for k in ("日期", "响应人", "投标人", "签章", "盖章"))
            or bool(re.fullmatch(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", txt))
        )
        if not is_sig_ctx:
            continue
        for m in _SIG_DATE_YMD_RE.finditer(txt):
            try:
                dt = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            if date(2020, 1, 1) <= dt <= today:
                found.append(dt)
    return max(found) if found else None


_BIDDER_COMPANY_RE = re.compile(
    r"(?:投标人|响应人|供应商|竞标人|应答人)\s*(?:名称|（[^）]{0,12}）|\([^)]{0,12}\))?\s*[:：]\s*"
    r"([\u4e00-\u9fffA-Za-z0-9（）()]{4,40}(?:有限公司|股份有限公司|集团公司|研究院|设计院))"
)


def _infer_bidder_company_name(view: Any) -> str:
    """Infer bidder legal entity name from cover/front bid letter when user left company_name_hint blank."""
    if view is None:
        return ""
    for p in getattr(view, "paragraphs", ())[:80]:
        m = _BIDDER_COMPANY_RE.search(str(getattr(p, "text", "") or ""))
        if m:
            return m.group(1).strip()
    for tbl in getattr(view, "tables", ())[:6]:
        for row in getattr(tbl, "rows", ())[:15]:
            joined = " : ".join(str(c or "").strip() for c in row if str(c or "").strip())
            m = _BIDDER_COMPANY_RE.search(joined)
            if m:
                return m.group(1).strip()
    return ""


def _execute_bid_audit_core(
    *,
    db: Database,
    store: LocalStore,
    bid_filename: str,
    bid_bytes: bytes,
    case_title: str,
    company_name_hint: str,
    tender_criteria: dict[str, Any],
    ceiling_wan: Decimal | None,
    bid_deadline: date | None,
    run_wps: bool,
    run_proof_ocr: bool,
    max_ocr_images: int,
    strict_pricing_redaction: bool = False,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress: StandaloneAuditProgress | None = None,
    ceiling_source_override: str | None = None,
    deadline_source_override: str | None = None,
    emit_manual_conflict_for_ceiling: bool = True,
    emit_manual_conflict_for_deadline: bool = True,
) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any], Decimal | None, date | None]:
    if llm_http_caller is None and _llm_backend() != "deepseek":
        raise FinalBidValidationError(
            "成品审标需要可用的大模型审核服务（DeepSeek），当前未配置或处于离线状态，无法启动审标。请在系统配置 DeepSeek API Key 后重试。"
        )
    if progress is not None:
        progress.start_step("rules", label="正在解析标书并构建全书结构索引…", detail=bid_filename, percent=17)
    lower_name = (bid_filename or "").strip().lower()
    is_pdf = lower_name.endswith(".pdf") or (not lower_name.endswith(".docx") and b"%PDF-" in bid_bytes[:1024])
    source_format = "pdf" if is_pdf else "docx"

    doc: Document | None = None
    pdf_reader: PdfReader | None = None
    precomputed_wps: dict[str, Any] | None = None
    if is_pdf:
        pdf_reader = _load_pdf_with_validation(bid_bytes)
        safe_name = Path(bid_filename or "成品投标文件.pdf").name[:240]
        if not safe_name.lower().endswith(".pdf"):
            safe_name += ".pdf"
    else:
        doc, precomputed_wps = _load_docx_with_rescue(bid_bytes, run_wps=run_wps)
        safe_name = Path(bid_filename or "成品投标文件.docx").name[:240]
        if not safe_name.lower().endswith(".docx"):
            safe_name += ".docx"

    # Zero-library standalone audit: only borrow optional company_name default, NEVER inject stale
    # archive_personnel / archive_qualifications (proofs are audited directly from uploaded scan pages).
    company_name = ""
    try:
        with db._transaction() as conn:
            company_name, _, _ = _load_company_context(conn, store)
    except Exception:
        pass
    eff_company_name = (company_name_hint or "").strip() or company_name
    archive_personnel: list[dict] = []
    archive_qualifications: list[dict] = []

    pdf_metrics: dict[str, Any] | None = None
    if is_pdf:
        assert pdf_reader is not None
        view, pdf_metrics = _extract_pdf_document_view(bid_bytes, pdf_reader)
    else:
        assert doc is not None
        view = _extract_document_view(doc)
    if not eff_company_name:
        eff_company_name = _infer_bidder_company_name(view)

    # Derive tender facts from structured tender_criteria + digest text
    ref_texts: list[tuple[str, str]] = []
    if tender_criteria.get("reference_digest"):
        ref_texts.append(("上传招标文件自动提取", str(tender_criteria["reference_digest"])))
    auto_facts = extract_reference_facts_from_texts(ref_texts)

    def _resolve_lot_ceiling(
        bid_view: Any, bid_fname: str, criteria_obj: dict[str, Any]
    ) -> tuple[Decimal | None, str]:
        lots = criteria_obj.get("lot_ceilings") or []
        if not isinstance(lots, list) or len(lots) < 2:
            return None, ""
        # Detect the bid's declared lot number from filename + head paragraphs (cover & bid letter)
        head_parts = [bid_fname or ""]
        for p in list(getattr(bid_view, "paragraphs", ()) or ())[:160]:
            txt = str(getattr(p, "text", "") or "").strip()
            if txt:
                head_parts.append(txt[:200])
        head_blob = "\n".join(head_parts)
        cn_map = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}

        def _lot_num(s: str) -> str | None:
            m = re.search(r"(?:第?\s*([一二三四五六七八九十\d]{1,2})\s*(?:标段|包|分包)|(?:标段|包|分包)\s*([一二三四五六七八九十\d]{1,2}))", s)
            if not m:
                return None
            tok = (m.group(1) or m.group(2) or "").strip()
            return cn_map.get(tok, tok) if tok else None

        bid_lot_counts: dict[str, int] = {}
        for m in re.finditer(r"(?:第?\s*([一二三四五六七八九十\d]{1,2})\s*(?:标段|包|分包)|(?:标段|包|分包)\s*([一二三四五六七八九十\d]{1,2}))", head_blob):
            tok = (m.group(1) or m.group(2) or "").strip()
            num = cn_map.get(tok, tok)
            if num:
                bid_lot_counts[num] = bid_lot_counts.get(num, 0) + 1
        if not bid_lot_counts:
            return None, ""
        bid_lot = max(bid_lot_counts.items(), key=lambda kv: kv[1])[0]
        for lc in lots:
            if not isinstance(lc, dict):
                continue
            lc_num = _lot_num(str(lc.get("lot_label") or ""))
            if lc_num == bid_lot and lc.get("ceiling_yuan"):
                try:
                    val = Decimal(str(lc["ceiling_yuan"])).quantize(Decimal("0.01"))
                    if val > 0:
                        return val, f"上传招标文件自动识别（{lc.get('lot_label')}）"
                except Exception:
                    continue
        return None, ""

    if ceiling_wan is not None and ceiling_wan > 0:
        eff_ceiling_yuan = (ceiling_wan * Decimal(10_000)).quantize(Decimal("0.01"))
        eff_ceiling_src = ceiling_source_override or "经办本次填报"
    else:
        lot_ceil_yuan, lot_ceil_src = _resolve_lot_ceiling(view, bid_filename, tender_criteria)
        if lot_ceil_yuan is not None:
            eff_ceiling_yuan = lot_ceil_yuan
            eff_ceiling_src = lot_ceil_src
        elif tender_criteria.get("ceiling_yuan"):
            eff_ceiling_yuan = Decimal(str(tender_criteria["ceiling_yuan"])).quantize(Decimal("0.01"))
            eff_ceiling_src = "上传招标文件自动识别"
        else:
            eff_ceiling_yuan = auto_facts["ceiling_yuan"]
            eff_ceiling_src = auto_facts["ceiling_source"]

    eff_deadline = bid_deadline
    eff_deadline_src = (deadline_source_override or "经办本次填报") if bid_deadline is not None else ""
    if eff_deadline is None and tender_criteria.get("bid_deadline"):
        try:
            eff_deadline = date.fromisoformat(str(tender_criteria["bid_deadline"])[:10])
            eff_deadline_src = "上传招标文件自动识别"
        except ValueError:
            eff_deadline = None
    if eff_deadline is None:
        eff_deadline = auto_facts["bid_deadline"]
        eff_deadline_src = auto_facts["bid_deadline_source"]

    eff_tender_code = tender_criteria.get("tender_code") or auto_facts["tender_code"]
    eff_project_name = tender_criteria.get("project_name") or case_title

    if is_pdf:
        assert pdf_metrics is not None
        wps_result = {
            "status": "skipped",
            "error_reason": None,
            "page_count": pdf_metrics["page_count"],
            "toc_entry_count": pdf_metrics["toc_entry_count"],
            "blank_pages": pdf_metrics["blank_pages"],
            "field_errors": pdf_metrics["field_errors"],
        }
    elif precomputed_wps is not None:
        wps_result = precomputed_wps
    else:
        wps_result = (
            _run_wps_refresh(bid_bytes)
            if run_wps
            else {"status": "skipped", "error_reason": None, "intentional_out_of_scope": True}
        )

    ctx = AuditContext(
        doc=doc,
        view=view,
        raw_bytes=bid_bytes,
        filename=safe_name,
        source_format=source_format,
        project_name=eff_project_name,
        company_name=eff_company_name,
        ceiling_yuan=eff_ceiling_yuan,
        ceiling_source=eff_ceiling_src,
        price_terms=tender_criteria.get("price_terms") or {},
        bid_deadline=eff_deadline,
        bid_deadline_source=eff_deadline_src,
        tender_code=eff_tender_code,
        draft_docx_bytes=None,
        issues_docx_bytes=None,
        archive_personnel=archive_personnel,
        archive_qualifications=archive_qualifications,
        wps_result=wps_result,
        pdf_metrics=pdf_metrics,
    )
    base_report = evaluate_final_bid(ctx)
    ceiling_label = "沿用上版手填" if str(ceiling_source_override or "").startswith("沿用") else "经办本次手填"
    deadline_label = "沿用上版手填" if str(deadline_source_override or "").startswith("沿用") else "经办本次手填"
    _append_manual_conflict_warnings(
        base_report,
        ceiling_wan=ceiling_wan if emit_manual_conflict_for_ceiling else None,
        tender_criteria=tender_criteria,
        bid_deadline=bid_deadline if emit_manual_conflict_for_deadline else None,
        ceiling_label=ceiling_label,
        deadline_label=deadline_label,
    )
    # Online-only Codex architecture: retire legacy local heuristic regex judges (LP# pricing regex blockers,
    # 164-date-slot / blank-PM regexes, low-res pixel alarms, heuristic date regexes). Keep ONLY zero-FP
    # mechanical signals (`todo_and_highlight`, explicit broken Word field errors, unrendered template tags,
    # and explicit user-manual vs tender conflict warnings); all pricing/date/form/image judgments run via
    # the 5 Codex specialists equipped with `table_compute`, `eval_math`, and arbitrary-angle vision!
    _kept_mechanical_findings: list[dict[str, Any]] = []
    for f in base_report.get("findings") or []:
        cid = str(f.get("check_id") or "")
        src = str(f.get("source") or "")
        ttl = str(f.get("title") or "")
        if src == "manual_conflict_warning" or cid in {"todo_and_highlight", "draft_diff_and_p0"}:
            _kept_mechanical_findings.append(f)
        elif cid == "wps_and_layout" and ("域" in ttl or "错误!" in ttl or "空白页" in ttl):
            _kept_mechanical_findings.append(f)
        elif cid == "placeholders_and_refs" and any(k in ttl for k in ("未渲染", "模板占位", "待补", "错误!", "TBD")):
            _kept_mechanical_findings.append(f)
    base_report["findings"] = _kept_mechanical_findings
    for chk in base_report.get("checks") or []:
        cid_c = str(chk.get("check_id") or "")
        if cid_c == "archive_personnel_and_certs":
            chk["summary"] = "独立审标模式 · 证照与人员状态以本次上传的标书原件核验为准"
        c_list = [f for f in _kept_mechanical_findings if f.get("check_id") == cid_c]
        cb = sum(1 for f in c_list if f.get("severity") == "blocker")
        cw = sum(1 for f in c_list if f.get("severity") == "warning")
        ci = sum(1 for f in c_list if f.get("severity") == "info")
        chk["blocker_count"] = cb
        chk["warning_count"] = cw
        chk["info_count"] = ci
        if cb > 0:
            chk["status"] = "fail"
        elif cw > 0:
            chk["status"] = "warning"
        elif chk.get("status") in {"fail", "warning", "pass"}:
            chk["status"] = "pass"
        if cid_c == "pricing_and_arithmetic" and not c_list:
            chk["summary"] = "已交由独立匿名报价专窗核算"
        elif cid_c == "dates_and_deadline" and not c_list:
            chk["summary"] = "日期与时效由智能核验专窗统一校验"
        elif cid_c == "placeholders_and_refs" and not c_list:
            chk["summary"] = "未发现硬性未渲染模板标签（表单填报由商务专窗核验）"
        elif cid_c == "wps_and_layout" and not c_list:
            chk["summary"] = "版面与域结构未见明显异常"
    base_report["counts"] = {
        "blocker": sum(1 for f in _kept_mechanical_findings if f.get("severity") == "blocker"),
        "warning": sum(1 for f in _kept_mechanical_findings if f.get("severity") == "warning"),
        "info": sum(1 for f in _kept_mechanical_findings if f.get("severity") == "info"),
        "checks_total": len(base_report.get("checks") or []),
        "checks_passed": sum(1 for c in (base_report.get("checks") or []) if c.get("status") == "pass"),
    }
    if progress is not None:
        pg_note = f"{wps_result.get('page_count')} 页 · " if wps_result.get("page_count") else ""
        ch_count = len({getattr(p, "chapter", "") or "封面/前置" for p in (getattr(view, "paragraphs", ()) or ())})
        tbl_count = len(getattr(view, "tables", ()) or ())
        mech_cnt = len(_kept_mechanical_findings)
        mech_note = f" · 检出 {mech_cnt} 处高亮/待补" if mech_cnt else ""
        progress.finish_step(
            "rules",
            detail=f"{pg_note}已构建 {ch_count} 章 · {tbl_count} 张表结构索引{mech_note}",
            percent=22,
        )

    # Smart reference-date fallback: if tender didn't state bid_deadline and user didn't supply one,
    # detect the bid's own cover/signature date for historical/archived bids (>14 days before today)
    # so valid certificates at submission time aren't falsely flagged as expired against today!
    ref_date_eff = eff_deadline
    ref_date_note = ""
    if ref_date_eff is None:
        sig_dt = _infer_bid_signature_reference_date(view)
        if sig_dt is not None and (date.today() - sig_dt).days > 14:
            ref_date_eff = sig_dt
            ref_date_note = f"招标文件未载明开标截止日且未手填，已自动按标书签署日 {sig_dt.isoformat()} 作为证照与社保时效核验基准"
        else:
            ref_date_eff = date.today()

    # Zero-library proof & performance OCR audit (full-coverage OCR + parallel scoped DeepSeek LLM auditors)
    proof_audit = audit_bid_proofs(
        bid_bytes,
        source_format,
        view=view,
        doc=doc,
        tender_criteria=tender_criteria,
        bid_deadline=ref_date_eff,
        store=store,
        run_ocr=run_proof_ocr,
        max_ocr_images=max_ocr_images,
        ocr_transport=ocr_transport,
        include_ocr_pages=True,
        progress=progress,
    )
    if ref_date_note:
        proof_audit["reference_date_note"] = ref_date_note
    if progress is not None:
        ocr_meta = proof_audit.get("ocr") or {}
        if not run_proof_ocr:
            progress.finish_step("ocr", detail="未开启扫描件识图", status="skipped", percent=72)
        else:
            progress.finish_step(
                "ocr",
                detail=ocr_meta.get("message") or f"已识别 {ocr_meta.get('recognized_count', 0)} 张证明图",
                status="done" if ocr_meta.get("status") in {"completed", "no_images"} else "warning",
                percent=72,
            )
    ocr_pages = proof_audit.pop("_ocr_pages", [])
    proof_image_bytes = proof_audit.pop("_proof_image_bytes", {})
    redactor = proof_audit.pop("_redactor", None)
    ocr_failed_items = proof_audit.pop("_ocr_failed_items", [])
    pdf_page_map = extract_pdf_section_page_map(
        bid_bytes if is_pdf else wps_result.get("refreshed_pdf_bytes"),
        view,
        blank_pages=wps_result.get("blank_pages"),
    )
    announcement_dt: date | None = None
    if tender_criteria.get("announcement_date"):
        try:
            announcement_dt = date.fromisoformat(str(tender_criteria["announcement_date"])[:10])
        except ValueError:
            announcement_dt = None
    if progress is not None:
        progress.start_step(
            "llm",
            label="正在启动多专窗自主查证（支持调表 / 精确算术 / 原图复看）…",
            detail="并行核验：证照信誉 · 人员社保 · 业绩合同 · 匿名报价与清单 · 商务与技术正文",
            percent=74,
        )
    existing_pricing_findings: list[dict[str, Any]] = []
    local_business_findings: list[dict[str, Any]] = []
    lb_seq = 0
    for f in base_report.get("findings") or []:
        if f.get("source") == "manual_conflict_warning":
            continue
        if f.get("check_id") in {"wps_and_layout", "placeholders_and_refs", "dates_and_deadline"}:
            lb_seq += 1
            f["candidate_id"] = f"LB{lb_seq}"
            local_business_findings.append(f)

    enhance_kwargs: dict[str, Any] = {
        "store": store,
        "db": db,
        "source_format": source_format,
        "project_name": eff_project_name,
        "company_name": eff_company_name,
        "pricing_meta": base_report.get("pricing"),
        "existing_pricing_findings": existing_pricing_findings,
        "strict_pricing_redaction": False,
        "pdf_page_map": pdf_page_map,
        "redactor": redactor,
        "ocr_failed_items": ocr_failed_items,
        "http_caller": llm_http_caller,
        "on_module_event": (progress.update_llm_module if progress is not None else None),
    }
    if getattr(enhance_proof_audit_with_llm, "__module__", "").endswith("standalone_llm_auditor"):
        enhance_kwargs["local_business_findings"] = local_business_findings
        enhance_kwargs["proof_image_bytes"] = proof_image_bytes

    proof_audit = enhance_proof_audit_with_llm(
        proof_audit,
        ocr_pages,
        view,
        tender_criteria,
        ref_date_eff,
        announcement_dt,
        **enhance_kwargs,
    )
    if progress is not None:
        lm = proof_audit.get("llm_audit") or {}
        if lm.get("status") == "offline":
            progress.finish_step("llm", detail="离线模式（仅执行基础规则核验）", status="skipped", percent=95)
        else:
            progress.finish_step(
                "llm",
                detail=f"{lm.get('modules_ok', 0)}/{lm.get('modules_total', 4)} 项深度核验已完成",
                status="done" if lm.get("status") == "completed" else "warning",
                percent=95,
            )

    merged_report = _merge_proof_checks_into_report(
        base_report,
        proof_audit,
        wps_result=wps_result,
        source_format=source_format,
        view=view,
        pdf_page_map=pdf_page_map,
    )
    eff_ceiling_wan = (
        (eff_ceiling_yuan / Decimal(10_000)).quantize(Decimal("0.000001"))
        if eff_ceiling_yuan is not None
        else None
    )
    return safe_name, source_format, merged_report, proof_audit, wps_result, eff_ceiling_wan, eff_deadline


XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TXT_MEDIA_TYPE = "text/plain; charset=utf-8"


def _validate_and_store_tender_bundle(
    case_id: str,
    store: LocalStore,
    tender_files: list[tuple[str, bytes]],
    *,
    db: Database | None = None,
    run_proof_ocr: bool,
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress: StandaloneAuditProgress | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate, immutably store, and extract unified criteria from 1..N tender files (main + attachments)."""
    if progress is not None:
        progress.start_step(
            "tender",
            label=f"正在读取 {len(tender_files)} 份招标文件及附件…",
            detail="文件角色识别、提取限价、截止日与废标条款",
            percent=6,
        )
    from .bid_proof_auditor import _extract_docx_natural_order_text, _read_xlsx_bytes_text

    prepared: list[tuple[str, bytes]] = []
    stored_records: list[dict[str, Any]] = []
    batch_tag = uuid4().hex[:8]

    for idx, (raw_name, blob) in enumerate(tender_files):
        safe_name = Path(raw_name).name[:240]
        lower = safe_name.lower()
        if lower.endswith((".xlsx", ".xlsm")):
            try:
                _read_xlsx_bytes_text(blob)
            except Exception as exc:
                raise FinalBidValidationError(f"招标附件《{safe_name}》无法读取（{exc}），请确认未设置打开密码。") from exc
            ext = "xlsm" if lower.endswith(".xlsm") else "xlsx"
        elif lower.endswith(".txt"):
            ext = "txt"
        elif lower.endswith(".pdf") or (not lower.endswith(".docx") and b"%PDF-" in blob[:1024]):
            _load_pdf_with_validation(blob)
            ext = "pdf"
        else:
            try:
                _load_docx_with_rescue(blob, run_wps=False)
            except Exception:
                try:
                    _extract_docx_natural_order_text(blob)
                except Exception as exc:
                    raise FinalBidValidationError(f"招标 Word 文件《{safe_name}》无法读取，请确认未加密且未损坏。") from exc
            ext = "docx"

        fid = uuid4().hex[:12]
        key = f"standalone-audits/{case_id}/tenders/{batch_tag}-{idx + 1:02d}-{fid}.{ext}"
        _store_immutable_bytes(store, key, blob)
        prepared.append((safe_name, blob))
        stored_records.append({
            "file_id": fid,
            "filename": safe_name,
            "role": "main" if idx == 0 else "attachment",
            "format": ext,
            "storage_key": key,
            "sha256": hashlib.sha256(blob).hexdigest(),
            "size_bytes": len(blob),
        })

    criteria = extract_tender_bundle_criteria(
        prepared,
        store=store,
        run_ocr=run_proof_ocr,
        ocr_transport=ocr_transport,
        include_full_text=True,
    )
    full_tender_text = str(criteria.pop("_full_text", "") or "")
    if full_tender_text.strip():
        if progress is not None:
            progress.update_llm_module("tender_criteria", "running", f"正在智能提取 {len(prepared)} 份招标文件要求…")
        criteria = extract_tender_criteria_llm(
            full_tender_text,
            criteria,
            store=store,
            db=db,
            http_caller=llm_http_caller,
        )
        if progress is not None:
            le = criteria.get("llm_extraction") or {}
            st = "done" if le.get("status") == "completed" else ("skipped" if le.get("status") == "offline" else "failed")
            progress.update_llm_module("tender_criteria", st, "")
    if progress is not None:
        dl_txt = f"开标日 {criteria['bid_deadline']}" if criteria.get("bid_deadline") else "未检出开标日"
        ceil_txt = f" · 限价 {criteria['ceiling_wan']} 万" if criteria.get("ceiling_wan") is not None else ""
        unrel_cnt = len(criteria.get("suspected_unrelated_files") or ())
        intern_cnt = len(criteria.get("excluded_internal_files") or ())
        triage_txt = ""
        if unrel_cnt:
            triage_txt += f" · 发现 {unrel_cnt} 份疑似非本项目文件"
        if intern_cnt:
            triage_txt += f" · 已排除 {intern_cnt} 份内部底稿"
        progress.finish_step("tender", detail=f"{len(prepared)} 份文件 · {dl_txt}{ceil_txt}{triage_txt}", percent=16)
    src_metas = criteria.get("source_files") or []
    for idx, rec in enumerate(stored_records):
        sm = src_metas[idx] if idx < len(src_metas) and isinstance(src_metas[idx], dict) else {}
        rec["pages"] = int(sm.get("pages") or 0)
        rec["ocr_pages"] = int(sm.get("ocr_pages") or 0)
        rec["chars"] = int(sm.get("chars") or 0)
    criteria["tender_files"] = stored_records

    primary = stored_records[0]
    primary_meta = {
        "tender_filename": primary["filename"],
        "tender_storage_key": primary["storage_key"],
        "tender_sha256": primary["sha256"],
        "tender_size_bytes": primary["size_bytes"],
    }
    return criteria, primary_meta


def create_standalone_audit_case_and_run(
    db: Database,
    store: LocalStore,
    actor_id: str,
    *,
    bid_filename: str,
    bid_bytes: bytes,
    tender_filename: str | None = None,
    tender_bytes: bytes | None = None,
    tender_files: list[tuple[str, bytes]] | None = None,
    precomputed_tender_criteria: dict[str, Any] | None = None,
    title: str = "",
    company_name_hint: str = "",
    ceiling_wan: Decimal | None = None,
    bid_deadline: date | None = None,
    run_wps: bool = True,
    run_proof_ocr: bool = True,
    strict_pricing_redaction: bool = False,
    max_ocr_images: int = DEFAULT_MAX_OCR_IMAGES,
    notes: str = "",
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress_id: str | None = None,
    progress: StandaloneAuditProgress | None = None,
) -> dict[str, Any]:
    """Create a standalone audit case (with optional 1..N tender files) and immediately run v1 audit."""
    case_id = uuid4().hex
    tender_criteria: dict[str, Any] = {}
    tender_key: str | None = None
    tender_sha: str | None = None
    tender_size: int | None = None
    safe_tender_name: str | None = None

    effective_tenders: list[tuple[str, bytes]] = list(tender_files or [])
    if not effective_tenders and tender_bytes and tender_filename:
        effective_tenders = [(tender_filename, tender_bytes)]

    ocr_lbl = "扫描证明识图"
    if progress is None:
        progress = StandaloneAuditProgress(
            actor_id,
            progress_id,
            has_tender=bool(effective_tenders or precomputed_tender_criteria),
            run_ocr=run_proof_ocr,
            run_pricing_llm=True,
            ocr_engine_label=ocr_lbl,
            mode="create",
            title=title,
            bid_filename=Path(bid_filename or "").name[:240],
            case_id=case_id,
            store=store,
        )
    try:
        if precomputed_tender_criteria and not effective_tenders:
            tender_criteria = dict(precomputed_tender_criteria)
            progress.finish_step("tender", detail="已直接复用招标速拆条件包", status="done", percent=15)
        elif effective_tenders and precomputed_tender_criteria:
            # Store files immutably while reusing already-extracted criteria (zero duplicate LLM call!)
            stored_tfiles: list[dict[str, Any]] = []
            batch_tag = uuid4().hex[:8]
            for idx_t, (tname, tblob) in enumerate(effective_tenders):
                sname = Path(tname).name[:240]
                ext = Path(sname).suffix.lower().lstrip(".") or "pdf"
                tkey = f"standalone-audits/{case_id}/tender-{batch_tag}-{idx_t + 1}.{ext}"
                tsha = hashlib.sha256(tblob).hexdigest()
                _store_immutable_bytes(store, tkey, tblob)
                stored_tfiles.append({
                    "file_id": f"tf{idx_t + 1}_{batch_tag[:6]}",
                    "filename": sname,
                    "role": "main" if idx_t == 0 else "attachment",
                    "format": ext,
                    "storage_key": tkey,
                    "sha256": tsha,
                    "size_bytes": len(tblob),
                    "pages": 0,
                    "ocr_pages": 0,
                })
            tender_criteria = dict(precomputed_tender_criteria)
            tender_criteria["tender_files"] = stored_tfiles
            # Hydrate `_per_file_texts` locally (reusing OCR cache, zero duplicate tender LLM call)
            # so `pricing_audit` and `body_semantics` receive full XLSX BOQ & verbatim tender pages on fromUnpack handoff!
            if not tender_criteria.get("_per_file_texts"):
                try:
                    hydrated = extract_tender_bundle_criteria(
                        [(rec["filename"], blob) for rec, (_, blob) in zip(stored_tfiles, effective_tenders)],
                        store=store,
                        run_ocr=run_proof_ocr,
                        ocr_transport=ocr_transport,
                        include_full_text=True,
                    )
                    hydrated.pop("_full_text", None)
                    if hydrated.get("_per_file_texts"):
                        tender_criteria["_per_file_texts"] = hydrated["_per_file_texts"]
                    src_metas = hydrated.get("source_files") or []
                    for idx_h, rec in enumerate(stored_tfiles):
                        sm = src_metas[idx_h] if idx_h < len(src_metas) and isinstance(src_metas[idx_h], dict) else {}
                        rec["pages"] = int(sm.get("pages") or rec.get("pages") or 0)
                        rec["ocr_pages"] = int(sm.get("ocr_pages") or rec.get("ocr_pages") or 0)
                        rec["chars"] = int(sm.get("chars") or 0)
                except Exception:
                    logger.warning("Failed to hydrate _per_file_texts for fromUnpack handoff %s", case_id, exc_info=True)
            safe_tender_name = stored_tfiles[0]["filename"]
            tender_key = stored_tfiles[0]["storage_key"]
            tender_sha = stored_tfiles[0]["sha256"]
            tender_size = stored_tfiles[0]["size_bytes"]
            progress.finish_step("tender", detail=f"已直接复用招标速拆的 {len(stored_tfiles)} 份文件与条件", status="done", percent=15)
        elif effective_tenders:
            tender_criteria, primary_meta = _validate_and_store_tender_bundle(
                case_id,
                store,
                effective_tenders,
                db=db,
                run_proof_ocr=run_proof_ocr,
                ocr_transport=ocr_transport,
                llm_http_caller=llm_http_caller,
                progress=progress,
            )
            safe_tender_name = primary_meta["tender_filename"]
            tender_key = primary_meta["tender_storage_key"]
            tender_sha = primary_meta["tender_sha256"]
            tender_size = primary_meta["tender_size_bytes"]

        eff_title = (
            (title or "").strip()[:200]
            or str(tender_criteria.get("project_name") or "").strip()[:200]
            or Path(bid_filename or "独立标书审核").stem[:200]
            or "独立标书审核"
        )
        progress.update_meta(title=eff_title)

        safe_name, source_format, report, proof_audit, wps_result, eff_ceiling_wan, eff_deadline = _execute_bid_audit_core(
            db=db,
            store=store,
            bid_filename=bid_filename,
            bid_bytes=bid_bytes,
            case_title=eff_title,
            company_name_hint=company_name_hint,
            tender_criteria=tender_criteria,
            ceiling_wan=ceiling_wan,
            bid_deadline=bid_deadline,
            run_wps=run_wps,
            run_proof_ocr=run_proof_ocr,
            max_ocr_images=max_ocr_images,
            strict_pricing_redaction=strict_pricing_redaction,
            ocr_transport=ocr_transport,
            llm_http_caller=llm_http_caller,
            progress=progress,
        )
        progress.start_step("save", label="正在归档原件并生成体检报告…", detail="写入不可变快照与体检明细", percent=97)
    except Exception as exc:
        progress.fail(str(exc) or type(exc).__name__)
        raise

    audit_id = uuid4().hex
    try:
        prefix = f"standalone-audits/{case_id}/v1-{audit_id}"
        src_key = f"{prefix}/source.{source_format}"
        src_sha = hashlib.sha256(bid_bytes).hexdigest()
        _store_immutable_bytes(store, src_key, bid_bytes)

        ref_docx_key = ref_docx_sha = ref_pdf_key = ref_pdf_sha = None
        ref_docx_len = ref_pdf_len = None
        if source_format == "docx" and wps_result.get("status") == "refreshed":
            rd = wps_result["refreshed_docx_bytes"]
            rp = wps_result["refreshed_pdf_bytes"]
            ref_docx_key = f"{prefix}/refreshed.docx"
            ref_docx_sha = hashlib.sha256(rd).hexdigest()
            ref_docx_len = len(rd)
            _store_immutable_bytes(store, ref_docx_key, rd)
            ref_pdf_key = f"{prefix}/delivery.pdf"
            ref_pdf_sha = hashlib.sha256(rp).hexdigest()
            ref_pdf_len = len(rp)
            _store_immutable_bytes(store, ref_pdf_key, rp)

        counts = report["counts"]
        manual_ceiling_wan = _manual_ceiling_snapshot_value(ceiling_wan)
        manual_bid_deadline = bid_deadline.isoformat() if bid_deadline is not None else None
        ceiling_wan_dec = _coerce_decimal(ceiling_wan)
        create_ceiling_source_fallback = (
            "经办本次填报"
            if ceiling_wan_dec is not None and ceiling_wan_dec > 0
            else (
                "上传招标文件自动识别"
                if (tender_criteria.get("ceiling_yuan") or tender_criteria.get("ceiling_wan"))
                else ""
            )
        )
        create_deadline_source_fallback = (
            "经办本次填报"
            if bid_deadline is not None
            else ("上传招标文件自动识别" if tender_criteria.get("bid_deadline") else "")
        )
        snapshot_precision = _build_snapshot_precision_fields(
            report,
            eff_ceiling_wan=eff_ceiling_wan,
            eff_deadline=eff_deadline,
            manual_ceiling_wan=manual_ceiling_wan,
            manual_bid_deadline=manual_bid_deadline,
            ceiling_source_fallback=create_ceiling_source_fallback,
            deadline_source_fallback=create_deadline_source_fallback,
        )
        version_snapshot = _build_version_tender_snapshot(
            tender_criteria=tender_criteria,
            tender_filename=safe_tender_name,
            tender_storage_key=tender_key,
            tender_sha256=tender_sha,
            tender_size_bytes=tender_size,
            company_name_hint=(company_name_hint or "").strip()[:160],
            **snapshot_precision,
        )
        report_with_snapshot = {**report, _VERSION_TENDER_SNAPSHOT_KEY: version_snapshot}
        with db._transaction() as conn:
            actor = db._actor(conn, actor_id, lock=True)
            case_row = conn.execute(
                """INSERT INTO standalone_audit_cases (
                       case_id, owner_user_id, title,
                       tender_filename, tender_storage_key, tender_sha256, tender_size_bytes,
                       tender_criteria_json, company_name_hint, ceiling_wan, bid_deadline_date
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                   RETURNING *""",
                (
                    case_id, actor["user_id"], eff_title,
                    safe_tender_name, tender_key, tender_sha, tender_size,
                    json.dumps(tender_criteria, ensure_ascii=False),
                    (company_name_hint or "").strip()[:160],
                    eff_ceiling_wan, eff_deadline,
                ),
            ).fetchone()
            audit_row = conn.execute(
                """INSERT INTO standalone_bid_audits (
                       audit_id, case_id, owner_user_id, version_no, uploaded_by,
                       original_filename, source_storage_key, source_sha256, source_size_bytes,
                       refreshed_docx_key, refreshed_docx_sha256, refreshed_docx_bytes,
                       refreshed_pdf_key, refreshed_pdf_sha256, refreshed_pdf_bytes,
                       wps_status, wps_error_reason, page_count, toc_entry_count,
                       overall_status, blocker_count, warning_count, info_count,
                       ceiling_wan, bid_deadline_date, notes,
                       report_json, proof_audit_json
                   ) VALUES (
                       %s, %s, %s, 1, %s,
                       %s, %s, %s, %s,
                       %s, %s, %s,
                       %s, %s, %s,
                       %s, %s, %s, %s,
                       %s, %s, %s, %s,
                       %s, %s, %s,
                       %s::jsonb, %s::jsonb
                   )
                   RETURNING *""",
                (
                    audit_id, case_id, actor["user_id"], actor["user_id"],
                    safe_name, src_key, src_sha, len(bid_bytes),
                    ref_docx_key, ref_docx_sha, ref_docx_len,
                    ref_pdf_key, ref_pdf_sha, ref_pdf_len,
                    wps_result.get("status", "skipped"), wps_result.get("error_reason"),
                    wps_result.get("page_count"), wps_result.get("toc_entry_count"),
                    report["overall_status"], counts["blocker"], counts["warning"], counts["info"],
                    eff_ceiling_wan, eff_deadline, (notes or "").strip()[:500],
                    json.dumps(report_with_snapshot, ensure_ascii=False),
                    json.dumps(proof_audit, ensure_ascii=False),
                ),
            ).fetchone()
            db._audit(
                conn,
                "standalone_audit.created",
                actor_id=actor["user_id"],
                provenance={
                    "case_id": case_id,
                    "audit_id": audit_id,
                    "title": eff_title[:100],
                    "has_tender": bool(tender_key),
                    "ocr_recognized": int((proof_audit.get("ocr") or {}).get("recognized_count") or 0),
                    "overall_status": report["overall_status"],
                },
            )
            owner_username = actor["username"]
    except Exception as exc:
        progress.fail(str(exc) or type(exc).__name__)
        raise

    progress.complete(
        f"共检出 {counts['blocker']} 处红线、{counts['warning']} 处预警",
        case_id=case_id,
        audit_id=audit_id,
        version_no=1,
        overall_status=report["overall_status"],
        blocker_count=counts["blocker"],
        warning_count=counts["warning"],
        info_count=counts["info"],
        title=eff_title,
    )
    return {
        "case": {
            **_serialize_case_summary(dict(case_row), dict(audit_row), owner_username=owner_username),
            "tender_criteria": _public_tender_criteria(tender_criteria),
        },
        "versions": [_serialize_audit_version(dict(audit_row), include_detail=False)],
        "active_audit": _serialize_audit_version(dict(audit_row), include_detail=True),
    }


def add_standalone_audit_version(
    db: Database,
    store: LocalStore,
    actor_id: str,
    case_id: str,
    *,
    bid_filename: str,
    bid_bytes: bytes,
    tender_filename: str | None = None,
    tender_bytes: bytes | None = None,
    tender_files: list[tuple[str, bytes]] | None = None,
    company_name_hint: str | None = None,
    ceiling_wan: Decimal | None = None,
    bid_deadline: date | None = None,
    run_wps: bool = True,
    run_proof_ocr: bool = True,
    strict_pricing_redaction: bool = False,
    max_ocr_images: int = DEFAULT_MAX_OCR_IMAGES,
    notes: str = "",
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress_id: str | None = None,
    progress: StandaloneAuditProgress | None = None,
) -> dict[str, Any]:
    """Upload a revised bid version (v2, v3...) into an existing standalone audit case."""
    with db._transaction() as conn:
        case_row = _require_case(conn, db, actor_id, case_id, write=False)
        prev_audit_row = conn.execute(
            "SELECT * FROM standalone_bid_audits WHERE case_id = %s ORDER BY version_no DESC LIMIT 1",
            (case_id,),
        ).fetchone()
    prev_audit = dict(prev_audit_row) if prev_audit_row else None
    prev_manual_ceiling, prev_manual_deadline = _parse_previous_manual_inputs(prev_audit, case_row)

    tender_criteria = dict(case_row.get("tender_criteria_json") or {})
    new_tender_meta: dict[str, Any] | None = None
    effective_tenders: list[tuple[str, bytes]] = list(tender_files or [])
    if not effective_tenders and tender_bytes and tender_filename:
        effective_tenders = [(tender_filename, tender_bytes)]

    ocr_lbl = "扫描证明识图"
    if progress is None:
        progress = StandaloneAuditProgress(
            actor_id,
            progress_id,
            has_tender=bool(effective_tenders),
            run_ocr=run_proof_ocr,
            run_pricing_llm=True,
            ocr_engine_label=ocr_lbl,
            mode="revision",
            title=case_row["title"],
            bid_filename=Path(bid_filename or "").name[:240],
            case_id=case_id,
            store=store,
        )
    try:
        if effective_tenders:
            tender_criteria, new_tender_meta = _validate_and_store_tender_bundle(
                case_id,
                store,
                effective_tenders,
                db=db,
                run_proof_ocr=run_proof_ocr,
                ocr_transport=ocr_transport,
                llm_http_caller=llm_http_caller,
                progress=progress,
            )

        eff_company_hint = (
            company_name_hint.strip()
            if company_name_hint is not None and company_name_hint.strip()
            else (case_row.get("company_name_hint") or "")
        )
        if effective_tenders:
            eff_in_ceiling = ceiling_wan
            eff_in_deadline = bid_deadline
            ceiling_source_override = "经办本次填报" if ceiling_wan is not None else None
            deadline_source_override = "经办本次填报" if bid_deadline is not None else None
            manual_ceiling_wan = _manual_ceiling_snapshot_value(ceiling_wan)
            manual_bid_deadline = bid_deadline.isoformat() if bid_deadline is not None else None
        else:
            if ceiling_wan is not None:
                eff_in_ceiling = ceiling_wan
                ceiling_source_override = "经办本次填报"
                manual_ceiling_wan = _manual_ceiling_snapshot_value(ceiling_wan)
            elif prev_manual_ceiling is not None:
                eff_in_ceiling = prev_manual_ceiling
                ceiling_source_override = "沿用上版经办填报"
                manual_ceiling_wan = _manual_ceiling_snapshot_value(prev_manual_ceiling)
            else:
                eff_in_ceiling = None
                ceiling_source_override = None
                manual_ceiling_wan = None
            if bid_deadline is not None:
                eff_in_deadline = bid_deadline
                deadline_source_override = "经办本次填报"
                manual_bid_deadline = bid_deadline.isoformat()
            elif prev_manual_deadline is not None:
                eff_in_deadline = prev_manual_deadline
                deadline_source_override = "沿用上版经办填报"
                manual_bid_deadline = prev_manual_deadline.isoformat()
            else:
                eff_in_deadline = None
                deadline_source_override = None
                manual_bid_deadline = None
        eff_in_ceiling_dec = _coerce_decimal(eff_in_ceiling)

        safe_name, source_format, report, proof_audit, wps_result, eff_ceiling_wan, eff_deadline = _execute_bid_audit_core(
            db=db,
            store=store,
            bid_filename=bid_filename,
            bid_bytes=bid_bytes,
            case_title=case_row["title"],
            company_name_hint=eff_company_hint,
            tender_criteria=tender_criteria,
            ceiling_wan=eff_in_ceiling,
            bid_deadline=eff_in_deadline,
            run_wps=run_wps,
            run_proof_ocr=run_proof_ocr,
            max_ocr_images=max_ocr_images,
            strict_pricing_redaction=strict_pricing_redaction,
            ocr_transport=ocr_transport,
            llm_http_caller=llm_http_caller,
            progress=progress,
            ceiling_source_override=ceiling_source_override,
            deadline_source_override=deadline_source_override,
            emit_manual_conflict_for_ceiling=eff_in_ceiling_dec is not None and eff_in_ceiling_dec > 0,
            emit_manual_conflict_for_deadline=eff_in_deadline is not None,
        )
        progress.start_step("save", label="正在保存修订版本并生成复审报告…", detail="", percent=97)
    except Exception as exc:
        progress.fail(str(exc) or type(exc).__name__)
        raise

    audit_id = uuid4().hex
    cleanup_keys: list[str] = []
    conflict_message = "该审标案件的招标文件或基准条件已被其他提交更新，请刷新页面后重新上传复审"
    try:
        with db._transaction() as conn:
            locked_case = _require_case(conn, db, actor_id, case_id, write=True)
            if new_tender_meta is None and (
                locked_case.get("tender_storage_key") != case_row.get("tender_storage_key")
                or locked_case.get("tender_sha256") != case_row.get("tender_sha256")
            ):
                raise Conflict(conflict_message)
            ver_row = conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_ver FROM standalone_bid_audits WHERE case_id = %s",
                (case_id,),
            ).fetchone()
            version_no = int(ver_row["next_ver"])

            prefix = f"standalone-audits/{case_id}/v{version_no}-{audit_id}"
            src_key = f"{prefix}/source.{source_format}"
            src_sha = hashlib.sha256(bid_bytes).hexdigest()
            _store_immutable_bytes(store, src_key, bid_bytes)
            cleanup_keys.append(src_key)

            ref_docx_key = ref_docx_sha = ref_pdf_key = ref_pdf_sha = None
            ref_docx_len = ref_pdf_len = None
            if source_format == "docx" and wps_result.get("status") == "refreshed":
                rd = wps_result["refreshed_docx_bytes"]
                rp = wps_result["refreshed_pdf_bytes"]
                ref_docx_key = f"{prefix}/refreshed.docx"
                ref_docx_sha = hashlib.sha256(rd).hexdigest()
                ref_docx_len = len(rd)
                _store_immutable_bytes(store, ref_docx_key, rd)
                cleanup_keys.append(ref_docx_key)
                ref_pdf_key = f"{prefix}/delivery.pdf"
                ref_pdf_sha = hashlib.sha256(rp).hexdigest()
                ref_pdf_len = len(rp)
                _store_immutable_bytes(store, ref_pdf_key, rp)
                cleanup_keys.append(ref_pdf_key)

            if new_tender_meta is not None:
                conn.execute(
                    """UPDATE standalone_audit_cases
                          SET tender_filename = %s, tender_storage_key = %s, tender_sha256 = %s,
                              tender_size_bytes = %s, tender_criteria_json = %s::jsonb,
                              company_name_hint = %s, ceiling_wan = %s, bid_deadline_date = %s,
                              updated_at = clock_timestamp()
                        WHERE case_id = %s""",
                    (
                        new_tender_meta["tender_filename"],
                        new_tender_meta["tender_storage_key"],
                        new_tender_meta["tender_sha256"],
                        new_tender_meta["tender_size_bytes"],
                        json.dumps(tender_criteria, ensure_ascii=False),
                        eff_company_hint[:160],
                        eff_ceiling_wan,
                        eff_deadline,
                        case_id,
                    ),
                )
            else:
                conn.execute(
                    """UPDATE standalone_audit_cases
                          SET company_name_hint = %s, ceiling_wan = %s, bid_deadline_date = %s,
                              updated_at = clock_timestamp()
                        WHERE case_id = %s""",
                    (eff_company_hint[:160], eff_ceiling_wan, eff_deadline, case_id),
                )

            counts = report["counts"]
            if new_tender_meta is not None:
                snap_filename = new_tender_meta["tender_filename"]
                snap_key = new_tender_meta["tender_storage_key"]
                snap_sha = new_tender_meta["tender_sha256"]
                snap_size = new_tender_meta["tender_size_bytes"]
            else:
                snap_filename = case_row.get("tender_filename")
                snap_key = case_row.get("tender_storage_key")
                snap_sha = case_row.get("tender_sha256")
                snap_size = case_row.get("tender_size_bytes")
            if eff_in_ceiling_dec is not None and eff_in_ceiling_dec > 0:
                revision_ceiling_source_fallback = ceiling_source_override or "经办本次填报"
            elif tender_criteria.get("ceiling_yuan") or tender_criteria.get("ceiling_wan"):
                revision_ceiling_source_fallback = "上传招标文件自动识别"
            else:
                revision_ceiling_source_fallback = ""
            if eff_in_deadline is not None:
                revision_deadline_source_fallback = deadline_source_override or "经办本次填报"
            elif tender_criteria.get("bid_deadline"):
                revision_deadline_source_fallback = "上传招标文件自动识别"
            else:
                revision_deadline_source_fallback = ""
            snapshot_precision = _build_snapshot_precision_fields(
                report,
                eff_ceiling_wan=eff_ceiling_wan,
                eff_deadline=eff_deadline,
                manual_ceiling_wan=manual_ceiling_wan,
                manual_bid_deadline=manual_bid_deadline,
                ceiling_source_fallback=revision_ceiling_source_fallback,
                deadline_source_fallback=revision_deadline_source_fallback,
            )
            version_snapshot = _build_version_tender_snapshot(
                tender_criteria=tender_criteria,
                tender_filename=snap_filename,
                tender_storage_key=snap_key,
                tender_sha256=snap_sha,
                tender_size_bytes=snap_size,
                company_name_hint=eff_company_hint[:160],
                **snapshot_precision,
            )
            report_with_snapshot = {**report, _VERSION_TENDER_SNAPSHOT_KEY: version_snapshot}
            audit_row = conn.execute(
                """INSERT INTO standalone_bid_audits (
                       audit_id, case_id, owner_user_id, version_no, uploaded_by,
                       original_filename, source_storage_key, source_sha256, source_size_bytes,
                       refreshed_docx_key, refreshed_docx_sha256, refreshed_docx_bytes,
                       refreshed_pdf_key, refreshed_pdf_sha256, refreshed_pdf_bytes,
                       wps_status, wps_error_reason, page_count, toc_entry_count,
                       overall_status, blocker_count, warning_count, info_count,
                       ceiling_wan, bid_deadline_date, notes,
                       report_json, proof_audit_json
                   ) VALUES (
                       %s, %s, %s, %s, %s,
                       %s, %s, %s, %s,
                       %s, %s, %s,
                       %s, %s, %s,
                       %s, %s, %s, %s,
                       %s, %s, %s, %s,
                       %s, %s, %s,
                       %s::jsonb, %s::jsonb
                   )
                   RETURNING *""",
                (
                    audit_id, case_id, locked_case["owner_user_id"], version_no, actor_id,
                    safe_name, src_key, src_sha, len(bid_bytes),
                    ref_docx_key, ref_docx_sha, ref_docx_len,
                    ref_pdf_key, ref_pdf_sha, ref_pdf_len,
                    wps_result.get("status", "skipped"), wps_result.get("error_reason"),
                    wps_result.get("page_count"), wps_result.get("toc_entry_count"),
                    report["overall_status"], counts["blocker"], counts["warning"], counts["info"],
                    eff_ceiling_wan, eff_deadline, (notes or "").strip()[:500],
                    json.dumps(report_with_snapshot, ensure_ascii=False),
                    json.dumps(proof_audit, ensure_ascii=False),
                ),
            ).fetchone()
            db._audit(
                conn,
                "standalone_audit.version_added",
                actor_id=actor_id,
                provenance={"case_id": case_id, "audit_id": audit_id, "version_no": version_no, "overall_status": report["overall_status"]},
            )
    except Conflict:
        for key in cleanup_keys:
            try:
                path = store.resolve(key)
                if path.is_file():
                    path.unlink()
            except Exception:
                pass
        progress.fail(conflict_message)
        raise
    except Exception as exc:
        progress.fail(str(exc) or type(exc).__name__)
        raise

    progress.complete(
        f"v{version_no} 复审完成 · {counts['blocker']} 红线 / {counts['warning']} 预警",
        case_id=case_id,
        audit_id=audit_id,
        version_no=version_no,
        overall_status=report["overall_status"],
        blocker_count=counts["blocker"],
        warning_count=counts["warning"],
        info_count=counts["info"],
        title=case_row["title"],
    )
    return _serialize_audit_version(dict(audit_row), include_detail=True)


def _resolved_ocr_label() -> str:
    return "扫描证明识图"


def _new_progress_id(progress_id: str | None) -> str:
    return progress_id.strip() if is_valid_progress_id(progress_id) else f"aud_{uuid4().hex[:20]}"


# ---------------------------------------------------------------------------
# Bounded concurrency scheduler & disk staging for async standalone audits
# ---------------------------------------------------------------------------

_STAGING_DIR_NAME = "standalone-audit-staging"
_QUEUE_LOCK = threading.Lock()
_AUDIT_EXECUTOR: ThreadPoolExecutor | None = None
_AUDIT_EXECUTOR_WORKERS: int = 0
_ACTIVE_TASKS_TOTAL: int = 0
_RUNNING_TASKS_TOTAL: int = 0
_ACTIVE_BY_USER: dict[str, int] = {}


def _clamp_env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def _max_concurrent_audits() -> int:
    return _clamp_env_int("COMPANY_BID_STANDALONE_AUDIT_MAX_CONCURRENT", 2, 1, 4)


def _max_active_per_user() -> int:
    return _clamp_env_int("COMPANY_BID_STANDALONE_AUDIT_MAX_PER_USER", 3, 1, 10)


def _get_audit_executor() -> ThreadPoolExecutor:
    global _AUDIT_EXECUTOR, _AUDIT_EXECUTOR_WORKERS
    workers = _max_concurrent_audits()
    with _QUEUE_LOCK:
        if _AUDIT_EXECUTOR is None or _AUDIT_EXECUTOR_WORKERS != workers:
            old = _AUDIT_EXECUTOR
            _AUDIT_EXECUTOR = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="standalone-audit")
            _AUDIT_EXECUTOR_WORKERS = workers
            if old is not None:
                old.shutdown(wait=False)
        return _AUDIT_EXECUTOR


def _reset_audit_scheduler_for_tests() -> None:
    global _AUDIT_EXECUTOR, _AUDIT_EXECUTOR_WORKERS, _ACTIVE_TASKS_TOTAL, _RUNNING_TASKS_TOTAL
    with _QUEUE_LOCK:
        if _AUDIT_EXECUTOR is not None:
            _AUDIT_EXECUTOR.shutdown(wait=False)
        _AUDIT_EXECUTOR = None
        _AUDIT_EXECUTOR_WORKERS = 0
        _ACTIVE_TASKS_TOTAL = 0
        _RUNNING_TASKS_TOTAL = 0
        _ACTIVE_BY_USER.clear()


def _reserve_audit_slot(actor_id: str) -> int:
    global _ACTIVE_TASKS_TOTAL
    with _QUEUE_LOCK:
        if _ACTIVE_BY_USER.get(actor_id, 0) >= _max_active_per_user():
            raise FinalBidValidationError("您当前已有多个审标任务正在排队或执行中，请等待部分完成后再提交。")
        ahead = max(0, _ACTIVE_TASKS_TOTAL - (_max_concurrent_audits() - 1))
        _ACTIVE_TASKS_TOTAL += 1
        _ACTIVE_BY_USER[actor_id] = _ACTIVE_BY_USER.get(actor_id, 0) + 1
        return ahead


def _rollback_audit_slot(actor_id: str) -> None:
    global _ACTIVE_TASKS_TOTAL
    with _QUEUE_LOCK:
        _ACTIVE_TASKS_TOTAL = max(0, _ACTIVE_TASKS_TOTAL - 1)
        remaining = _ACTIVE_BY_USER.get(actor_id, 0) - 1
        if remaining > 0:
            _ACTIVE_BY_USER[actor_id] = remaining
        else:
            _ACTIVE_BY_USER.pop(actor_id, None)


def _begin_audit_worker() -> None:
    global _RUNNING_TASKS_TOTAL
    with _QUEUE_LOCK:
        _RUNNING_TASKS_TOTAL += 1


def _finish_audit_worker(actor_id: str) -> None:
    global _ACTIVE_TASKS_TOTAL, _RUNNING_TASKS_TOTAL
    with _QUEUE_LOCK:
        _ACTIVE_TASKS_TOTAL = max(0, _ACTIVE_TASKS_TOTAL - 1)
        _RUNNING_TASKS_TOTAL = max(0, _RUNNING_TASKS_TOTAL - 1)
        remaining = _ACTIVE_BY_USER.get(actor_id, 0) - 1
        if remaining > 0:
            _ACTIVE_BY_USER[actor_id] = remaining
        else:
            _ACTIVE_BY_USER.pop(actor_id, None)


def _safe_file_suffix(name: str, default: str = ".bin") -> str:
    suffix = Path(name or "").suffix
    cleaned = re.sub(r"[^A-Za-z0-9.]", "", suffix)[:16]
    return cleaned if cleaned and cleaned != "." else default


def _prepare_async_audit_inputs(
    store: LocalStore,
    eff_progress_id: str,
    *,
    bid_filename: str,
    bid_bytes: bytes | None,
    bid_path: Path | None,
    tender_filename: str | None,
    tender_bytes: bytes | None,
    tender_files: list[tuple[str, bytes]] | None,
    tender_paths: list[tuple[str, Path]] | None,
    staging_dir: Path | None,
) -> tuple[str, Path, Path | None, list[tuple[str, Path]]]:
    """Return (bid_filename, bid_path, staging_dir_to_cleanup, tender_paths)."""
    eff_bid_filename = Path(bid_filename or "").name[:240]
    eff_staging_dir: Path | None = Path(staging_dir) if staging_dir is not None else None

    eff_tender_paths: list[tuple[str, Path]] = []
    if tender_paths:
        for idx, (tname, tpath) in enumerate(tender_paths):
            tp = Path(tpath)
            if not tp.is_file() or tp.stat().st_size <= 0:
                raise FinalBidValidationError("招标文件为空")
            eff_tender_paths.append((Path(tname or tp.name).name[:240] or f"tender_{idx + 1}", tp))

    eff_tenders_mem: list[tuple[str, bytes]] = []
    if not eff_tender_paths:
        eff_tenders_mem = list(tender_files or [])
        if not eff_tenders_mem and tender_bytes and tender_filename:
            eff_tenders_mem = [(tender_filename, tender_bytes)]

    def _stage_tenders(stage_dir: Path) -> None:
        for idx, (tname, tblob) in enumerate(eff_tenders_mem):
            safe_tname = Path(tname or f"tender_{idx + 1}").name[:240] or f"tender_{idx + 1}"
            staged_tender = stage_dir / f"tender_{idx + 1:02d}{_safe_file_suffix(safe_tname)}"
            staged_tender.write_bytes(tblob or b"")
            eff_tender_paths.append((safe_tname, staged_tender))

    if bid_path is not None:
        bp = Path(bid_path)
        if not bp.is_file() or bp.stat().st_size <= 0:
            raise FinalBidValidationError("标书文件为空")
        if not eff_bid_filename:
            eff_bid_filename = bp.name[:240]
        if eff_tenders_mem:
            if eff_staging_dir is None:
                eff_staging_dir = store.resolve(f"{_STAGING_DIR_NAME}/{eff_progress_id}")
            try:
                eff_staging_dir.mkdir(parents=True, exist_ok=True)
                _stage_tenders(eff_staging_dir)
            except Exception:
                shutil.rmtree(eff_staging_dir, ignore_errors=True)
                raise
        return eff_bid_filename, bp, eff_staging_dir, eff_tender_paths

    if not bid_bytes:
        raise FinalBidValidationError("标书文件为空")
    if not eff_bid_filename:
        eff_bid_filename = "bid.docx"
    if eff_staging_dir is None:
        eff_staging_dir = store.resolve(f"{_STAGING_DIR_NAME}/{eff_progress_id}")
    try:
        eff_staging_dir.mkdir(parents=True, exist_ok=True)
        staged_bid = eff_staging_dir / f"bid{_safe_file_suffix(eff_bid_filename)}"
        staged_bid.write_bytes(bid_bytes)
        if eff_tenders_mem:
            _stage_tenders(eff_staging_dir)
    except Exception:
        shutil.rmtree(eff_staging_dir, ignore_errors=True)
        raise
    return eff_bid_filename, staged_bid, eff_staging_dir, eff_tender_paths


def cleanup_stale_standalone_audit_staging(
    store: LocalStore | None,
    *,
    max_age_seconds: float = 7200.0,
) -> int:
    """Delete orphaned staging subdirectories older than `max_age_seconds`."""
    if store is None:
        return 0
    try:
        directory = store.resolve(_STAGING_DIR_NAME)
    except Exception:
        return 0
    if not directory.is_dir():
        return 0
    now = time.time()
    removed = 0
    for child in directory.iterdir():
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            age = now - child.stat().st_mtime
            if age <= max_age_seconds:
                continue
            shutil.rmtree(child, ignore_errors=True)
            if not child.exists():
                removed += 1
        except OSError:
            continue
    return removed


def start_standalone_audit_case_async(
    db: Database,
    store: LocalStore,
    actor_id: str,
    *,
    bid_filename: str,
    bid_bytes: bytes | None = None,
    bid_path: Path | None = None,
    tender_filename: str | None = None,
    tender_bytes: bytes | None = None,
    tender_files: list[tuple[str, bytes]] | None = None,
    tender_paths: list[tuple[str, Path]] | None = None,
    staging_dir: Path | None = None,
    precomputed_tender_criteria: dict[str, Any] | None = None,
    title: str = "",
    company_name_hint: str = "",
    ceiling_wan: Decimal | None = None,
    bid_deadline: date | None = None,
    run_wps: bool = True,
    run_proof_ocr: bool = True,
    strict_pricing_redaction: bool = False,
    max_ocr_images: int = DEFAULT_MAX_OCR_IMAGES,
    notes: str = "",
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress_id: str | None = None,
) -> dict[str, Any]:
    """Register a persistent progress record synchronously and run the audit on a bounded pool."""
    with db._transaction() as conn:
        db._actor(conn, actor_id, lock=False)

    eff_progress_id = _new_progress_id(progress_id)
    fallback_bid_label = Path(bid_path).name if bid_path is not None else ""
    safe_bid_name = Path(bid_filename or fallback_bid_label or "独立标书审核").name[:240] or "独立标书审核"
    init_title = (
        (title or "").strip()[:200]
        or Path(bid_filename or fallback_bid_label or "独立标书审核").stem[:200]
        or "独立标书审核"
    )
    ahead = _reserve_audit_slot(actor_id)
    progress: StandaloneAuditProgress | None = None
    eff_staging_dir: Path | None = None
    submitted = False
    try:
        eff_bid_filename, eff_bid_path, eff_staging_dir, eff_tender_paths = _prepare_async_audit_inputs(
            store,
            eff_progress_id,
            bid_filename=bid_filename,
            bid_bytes=bid_bytes,
            bid_path=bid_path,
            tender_filename=tender_filename,
            tender_bytes=tender_bytes,
            tender_files=tender_files,
            tender_paths=tender_paths,
            staging_dir=staging_dir,
        )
        # Drop large in-memory upload references before the task waits in the queue.
        bid_bytes = None
        tender_bytes = None
        tender_files = None
        tender_paths = None

        progress = StandaloneAuditProgress(
            actor_id,
            eff_progress_id,
            has_tender=bool(eff_tender_paths or precomputed_tender_criteria),
            run_ocr=run_proof_ocr,
            run_pricing_llm=True,
            ocr_engine_label=_resolved_ocr_label(),
            mode="create",
            title=init_title,
            bid_filename=safe_bid_name,
            store=store,
        )
        if ahead > 0:
            progress.set_queued(ahead)
        worker_progress = progress

        def _worker() -> None:
            _begin_audit_worker()
            try:
                if eff_tender_paths or precomputed_tender_criteria:
                    worker_progress.start_step(
                        "tender",
                        label="审核资源已就绪，正在读取招标文件…",
                        detail=eff_bid_filename,
                        percent=8,
                    )
                else:
                    worker_progress.start_step(
                        "rules",
                        label="审核资源已就绪，正在启动标书解析…",
                        detail=eff_bid_filename,
                        percent=8,
                    )
                worker_bid_bytes = eff_bid_path.read_bytes()
                worker_tender_files = [
                    (tname, tpath.read_bytes()) for tname, tpath in eff_tender_paths
                ] or None
                create_standalone_audit_case_and_run(
                    db,
                    store,
                    actor_id,
                    bid_filename=eff_bid_filename,
                    bid_bytes=worker_bid_bytes,
                    tender_files=worker_tender_files,
                    precomputed_tender_criteria=precomputed_tender_criteria,
                    title=title,
                    company_name_hint=company_name_hint,
                    ceiling_wan=ceiling_wan,
                    bid_deadline=bid_deadline,
                    run_wps=run_wps,
                    run_proof_ocr=run_proof_ocr,
                    strict_pricing_redaction=strict_pricing_redaction,
                    max_ocr_images=max_ocr_images,
                    notes=notes,
                    ocr_transport=ocr_transport,
                    llm_http_caller=llm_http_caller,
                    progress_id=eff_progress_id,
                    progress=worker_progress,
                )
            except Exception as exc:
                logger.exception("Background standalone bid audit creation failed")
                worker_progress.fail(str(exc) or type(exc).__name__)
            finally:
                _finish_audit_worker(actor_id)
                if eff_staging_dir is not None:
                    shutil.rmtree(eff_staging_dir, ignore_errors=True)

        executor = _get_audit_executor()
        executor.submit(_worker)
        submitted = True
    except Exception as exc:
        if not submitted:
            if eff_staging_dir is not None:
                shutil.rmtree(eff_staging_dir, ignore_errors=True)
            if progress is not None:
                progress.fail(str(exc) or type(exc).__name__)
            _rollback_audit_slot(actor_id)
        raise

    return {
        "accepted": True,
        "progress_id": eff_progress_id,
        "status": "running",
        "mode": "create",
        "title": init_title,
        "bid_filename": safe_bid_name,
        "case_id": None,
    }


def start_standalone_audit_version_async(
    db: Database,
    store: LocalStore,
    actor_id: str,
    case_id: str,
    *,
    bid_filename: str,
    bid_bytes: bytes | None = None,
    bid_path: Path | None = None,
    tender_filename: str | None = None,
    tender_bytes: bytes | None = None,
    tender_files: list[tuple[str, bytes]] | None = None,
    tender_paths: list[tuple[str, Path]] | None = None,
    staging_dir: Path | None = None,
    company_name_hint: str | None = None,
    ceiling_wan: Decimal | None = None,
    bid_deadline: date | None = None,
    run_wps: bool = True,
    run_proof_ocr: bool = True,
    strict_pricing_redaction: bool = False,
    max_ocr_images: int = DEFAULT_MAX_OCR_IMAGES,
    notes: str = "",
    ocr_transport: Callable[[str, bytes, str, float], tuple[int, bytes]] | None = None,
    llm_http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    progress_id: str | None = None,
) -> dict[str, Any]:
    """Validate case write permission synchronously, then run revision audit on a bounded pool."""
    with db._transaction() as conn:
        case_row = _require_case(conn, db, actor_id, case_id, write=True)

    eff_progress_id = _new_progress_id(progress_id)
    fallback_bid_label = Path(bid_path).name if bid_path is not None else ""
    safe_bid_name = Path(bid_filename or fallback_bid_label or "独立标书审核").name[:240] or "独立标书审核"
    ahead = _reserve_audit_slot(actor_id)
    progress: StandaloneAuditProgress | None = None
    eff_staging_dir: Path | None = None
    submitted = False
    try:
        eff_bid_filename, eff_bid_path, eff_staging_dir, eff_tender_paths = _prepare_async_audit_inputs(
            store,
            eff_progress_id,
            bid_filename=bid_filename,
            bid_bytes=bid_bytes,
            bid_path=bid_path,
            tender_filename=tender_filename,
            tender_bytes=tender_bytes,
            tender_files=tender_files,
            tender_paths=tender_paths,
            staging_dir=staging_dir,
        )
        bid_bytes = None
        tender_bytes = None
        tender_files = None
        tender_paths = None

        progress = StandaloneAuditProgress(
            actor_id,
            eff_progress_id,
            has_tender=bool(eff_tender_paths),
            run_ocr=run_proof_ocr,
            run_pricing_llm=True,
            ocr_engine_label=_resolved_ocr_label(),
            mode="revision",
            title=case_row["title"],
            bid_filename=safe_bid_name,
            case_id=case_id,
            store=store,
        )
        if ahead > 0:
            progress.set_queued(ahead)
        worker_progress = progress

        def _worker() -> None:
            _begin_audit_worker()
            try:
                if eff_tender_paths:
                    worker_progress.start_step(
                        "tender",
                        label="审核资源已就绪，正在读取招标文件…",
                        detail=eff_bid_filename,
                        percent=8,
                    )
                else:
                    worker_progress.start_step(
                        "rules",
                        label="审核资源已就绪，正在启动标书解析…",
                        detail=eff_bid_filename,
                        percent=8,
                    )
                worker_bid_bytes = eff_bid_path.read_bytes()
                worker_tender_files = [
                    (tname, tpath.read_bytes()) for tname, tpath in eff_tender_paths
                ] or None
                add_standalone_audit_version(
                    db,
                    store,
                    actor_id,
                    case_id,
                    bid_filename=eff_bid_filename,
                    bid_bytes=worker_bid_bytes,
                    tender_files=worker_tender_files,
                    company_name_hint=company_name_hint,
                    ceiling_wan=ceiling_wan,
                    bid_deadline=bid_deadline,
                    run_wps=run_wps,
                    run_proof_ocr=run_proof_ocr,
                    strict_pricing_redaction=strict_pricing_redaction,
                    max_ocr_images=max_ocr_images,
                    notes=notes,
                    ocr_transport=ocr_transport,
                    llm_http_caller=llm_http_caller,
                    progress_id=eff_progress_id,
                    progress=worker_progress,
                )
            except Exception as exc:
                logger.exception("Background standalone bid audit revision failed for case %s", case_id)
                worker_progress.fail(str(exc) or type(exc).__name__)
            finally:
                _finish_audit_worker(actor_id)
                if eff_staging_dir is not None:
                    shutil.rmtree(eff_staging_dir, ignore_errors=True)

        executor = _get_audit_executor()
        executor.submit(_worker)
        submitted = True
    except Exception as exc:
        if not submitted:
            if eff_staging_dir is not None:
                shutil.rmtree(eff_staging_dir, ignore_errors=True)
            if progress is not None:
                progress.fail(str(exc) or type(exc).__name__)
            _rollback_audit_slot(actor_id)
        raise

    return {
        "accepted": True,
        "progress_id": eff_progress_id,
        "status": "running",
        "mode": "revision",
        "title": case_row["title"],
        "bid_filename": safe_bid_name,
        "case_id": case_id,
    }


def list_standalone_audit_cases(db: Database, actor_id: str) -> list[dict[str, Any]]:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id, lock=False)
        where_clause = "WHERE NOT c.archived" if actor["role"] == "superadmin" else "WHERE NOT c.archived AND c.owner_user_id = %s"
        params = () if actor["role"] == "superadmin" else (actor["user_id"],)
        cases = conn.execute(
            f"""SELECT c.*, u.username AS owner_username,
                       (SELECT count(*) FROM standalone_bid_audits s WHERE s.case_id = c.case_id) AS version_count
                  FROM standalone_audit_cases c
                  JOIN users u ON u.user_id = c.owner_user_id
                  {where_clause}
                 ORDER BY c.updated_at DESC, c.created_at DESC
                 LIMIT 100""",
            params,
        ).fetchall()
        latest_by_case: dict[str, dict[str, Any]] = {}
        for c in cases:
            latest = conn.execute(
                """SELECT * FROM standalone_bid_audits
                    WHERE case_id = %s
                    ORDER BY version_no DESC LIMIT 1""",
                (c["case_id"],),
            ).fetchone()
            if latest:
                latest_by_case[str(c["case_id"])] = dict(latest)

        by_audit_id: dict[str, int] = {}
        by_source_sha: dict[str, int] = {}
        try:
            harvest_rows = conn.execute(
                """SELECT v.source_metadata->>'audit_id' AS harvested_audit_id,
                          s.source_sha256 AS harvested_source_sha,
                          COUNT(DISTINCT v.material_id) AS cnt
                     FROM company_material_versions v
                     LEFT JOIN standalone_bid_audits s ON s.audit_id = v.source_metadata->>'audit_id'
                    WHERE v.availability <> 'inactive'
                      AND v.source_metadata->>'basis' = 'standalone_audit_harvest'
                      AND v.source_metadata->>'audit_id' IS NOT NULL
                    GROUP BY v.source_metadata->>'audit_id', s.source_sha256"""
            ).fetchall()
            for hr in harvest_rows:
                h = dict(hr)
                aid = str(h.get("harvested_audit_id") or "")
                sha = str(h.get("harvested_source_sha") or "")
                cnt = int(h.get("cnt") or 0)
                if aid and cnt > by_audit_id.get(aid, 0):
                    by_audit_id[aid] = cnt
                if sha and cnt > by_source_sha.get(sha, 0):
                    by_source_sha[sha] = cnt
        except Exception:
            # Lightweight/legacy FakeDB connections may not support this aggregate query.
            by_audit_id = {}
            by_source_sha = {}

        out: list[dict[str, Any]] = []
        for c in cases:
            latest = latest_by_case.get(str(c["case_id"]))
            latest_audit_id = str(latest.get("audit_id") or "") if latest else ""
            latest_source_sha = str(latest.get("source_sha256") or "") if latest else ""
            total, rec = _estimate_harvestable_counts(latest.get("proof_audit_json") if latest else None)
            direct_cnt = by_audit_id.get(latest_audit_id, 0) if latest_audit_id else 0
            same_sha_cnt = by_source_sha.get(latest_source_sha, 0) if latest_source_sha else 0
            eff_cnt = max(direct_cnt, same_sha_cnt)
            via_same_source = direct_cnt == 0 and same_sha_cnt > 0
            if latest is None or total == 0:
                harvest_status = "empty"
            elif eff_cnt > 0 and ((rec > 0 and eff_cnt >= rec) or eff_cnt >= total):
                harvest_status = "full"
            elif eff_cnt > 0:
                harvest_status = "partial"
            else:
                harvest_status = "none"
            out.append(
                _serialize_case_summary(
                    dict(c),
                    latest,
                    harvest_info={
                        "harvest_status": harvest_status,
                        "harvested_material_count": eff_cnt,
                        "harvestable_total_count": total,
                        "harvestable_recommended_count": rec,
                        "harvested_via_same_source": via_same_source,
                    },
                )
            )
    return out


def get_standalone_audit_case(db: Database, actor_id: str, case_id: str, *, audit_id: str | None = None) -> dict[str, Any]:
    with db._transaction() as conn:
        case_row = _require_case(conn, db, actor_id, case_id, write=False)
        owner = conn.execute("SELECT username FROM users WHERE user_id = %s", (case_row["owner_user_id"],)).fetchone()
        rows = conn.execute(
            """SELECT * FROM standalone_bid_audits
                WHERE case_id = %s
                ORDER BY version_no DESC""",
            (case_id,),
        ).fetchall()
    versions = [_serialize_audit_version(dict(r), include_detail=False) for r in rows]
    target = None
    if audit_id:
        target = next((r for r in rows if r["audit_id"] == audit_id), None)
        if target is None:
            raise NotFound("未找到指定的审核版本")
    elif rows:
        target = rows[0]
    summary = _serialize_case_summary(
        case_row,
        dict(rows[0]) if rows else None,
        owner_username=owner["username"] if owner else "",
    )
    if target is not None:
        target_dict = dict(target)
        frozen_ctx = _resolve_frozen_tender(
            target_dict,
            case_row,
            is_latest=bool(rows and target["audit_id"] == rows[0]["audit_id"]),
        )
        _apply_frozen_tender_context(summary, frozen_ctx, target_dict)
    else:
        summary["tender_criteria"] = _public_tender_criteria(case_row.get("tender_criteria_json"))
    return {
        "case": summary,
        "versions": versions,
        "active_audit": _serialize_audit_version(dict(target), include_detail=True) if target else None,
    }


def archive_standalone_audit_case(db: Database, actor_id: str, case_id: str) -> None:
    with db._transaction() as conn:
        _require_case(conn, db, actor_id, case_id, write=True)
        conn.execute(
            "UPDATE standalone_audit_cases SET archived = true, updated_at = clock_timestamp() WHERE case_id = %s",
            (case_id,),
        )
        db._audit(conn, "standalone_audit.archived", actor_id=actor_id, provenance={"case_id": case_id})


def _tender_media_type(filename: str) -> str:
    lower = (filename or "").lower()
    if lower.endswith(".pdf"):
        return PDF_MEDIA_TYPE
    if lower.endswith(".xlsx"):
        return XLSX_MEDIA_TYPE
    if lower.endswith(".txt"):
        return TXT_MEDIA_TYPE
    return DOCX_MEDIA_TYPE


def load_standalone_audit_file(
    db: Database,
    store: LocalStore,
    actor_id: str,
    case_id: str,
    audit_id: str,
    kind: str,
    *,
    file_id: str | None = None,
) -> tuple[bytes, str, str]:
    with db._transaction() as conn:
        case_row = _require_case(conn, db, actor_id, case_id, write=False)
        if kind in {"tender", "tender_file"}:
            target_row = conn.execute(
                "SELECT * FROM standalone_bid_audits WHERE case_id = %s AND audit_id = %s",
                (case_id, audit_id),
            ).fetchone()
            if target_row is None:
                raise NotFound("未找到该审核版本")
            newer_row = conn.execute(
                "SELECT 1 AS has_newer FROM standalone_bid_audits WHERE case_id = %s AND version_no > %s LIMIT 1",
                (case_id, target_row["version_no"]),
            ).fetchone()
            frozen_ctx = _resolve_frozen_tender(
                dict(target_row), case_row, is_latest=(newer_row is None)
            )
            if not frozen_ctx["has_tender"]:
                raise NotFound("本版本未上传招标文件")
            criteria = frozen_ctx["tender_criteria"]
            tfiles = criteria.get("tender_files") if isinstance(criteria, dict) else []
            tfiles = tfiles if isinstance(tfiles, list) else []
            key = frozen_ctx.get("tender_storage_key")
            fname = frozen_ctx.get("tender_filename") or "招标文件.pdf"
            if file_id and file_id != "primary":
                matched = next(
                    (
                        tf
                        for tf in tfiles
                        if isinstance(tf, dict) and str(tf.get("file_id") or "") == file_id
                    ),
                    None,
                )
                if matched is None:
                    raise NotFound("未找到指定的招标附件")
                key = str(matched.get("storage_key") or "")
                if not key:
                    raise NotFound("归档招标文件缺失")
                fname = str(matched.get("filename") or fname)
            elif not key:
                main_tf = next(
                    (
                        tf
                        for tf in tfiles
                        if isinstance(tf, dict) and tf.get("role") == "main" and tf.get("storage_key")
                    ),
                    None,
                ) or next(
                    (tf for tf in tfiles if isinstance(tf, dict) and tf.get("storage_key")),
                    None,
                )
                if main_tf is not None:
                    key = str(main_tf.get("storage_key"))
                    fname = str(main_tf.get("filename") or fname)
            if not key:
                raise NotFound("本版本未上传招标文件")
            path = store.resolve(key)
            if not path.is_file():
                raise NotFound("归档招标文件缺失")
            return path.read_bytes(), _tender_media_type(fname), fname

        row = conn.execute(
            """SELECT original_filename, version_no,
                      source_storage_key, refreshed_docx_key, refreshed_pdf_key
                 FROM standalone_bid_audits
                WHERE case_id = %s AND audit_id = %s""",
            (case_id, audit_id),
        ).fetchone()
    if row is None:
        raise NotFound("未找到该审核版本")
    stem = Path(row["original_filename"]).stem or "投标文件终稿"
    ver = int(row["version_no"])
    src_is_pdf = str(row["source_storage_key"] or "").lower().endswith(".pdf")
    if kind in {"source_file", "source_docx", "source_pdf"}:
        key = row["source_storage_key"]
        media = PDF_MEDIA_TYPE if src_is_pdf else DOCX_MEDIA_TYPE
        fname = f"{stem}_v{ver}_原上传稿.{'pdf' if src_is_pdf else 'docx'}"
    elif kind == "refreshed_docx":
        key, media, fname = row["refreshed_docx_key"], DOCX_MEDIA_TYPE, f"{stem}_v{ver}_目录更新版.docx"
    elif kind == "refreshed_pdf":
        key, media, fname = row["refreshed_pdf_key"], PDF_MEDIA_TYPE, f"{stem}_v{ver}_目录更新版_待核对.pdf"
    else:
        raise FinalBidValidationError("不支持的文件下载类型")
    if not key:
        raise NotFound("该版本尚未生成对应的 WPS 刷域成品文件")
    path = store.resolve(key)
    if not path.is_file():
        raise NotFound("归档文件缺失")
    return path.read_bytes(), media, fname


_AI_REVIEW_LOCKS_GUARD = threading.Lock()
_AI_REVIEW_LOCKS: dict[str, threading.Lock] = {}


def _get_ai_review_lock(audit_id: str) -> threading.Lock:
    with _AI_REVIEW_LOCKS_GUARD:
        lock = _AI_REVIEW_LOCKS.get(audit_id)
        if lock is None:
            lock = threading.Lock()
            _AI_REVIEW_LOCKS[audit_id] = lock
        return lock


def run_standalone_bid_ai_review(
    db: Database,
    library,
    actor_id: str,
    case_id: str,
    audit_id: str,
    *,
    force: bool = False,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> dict[str, Any]:
    """Run on-demand 5-dimension DeepSeek semantic deep review on a standalone audit version."""
    with _get_ai_review_lock(audit_id):
        return _run_standalone_bid_ai_review_unlocked(
            db,
            library,
            actor_id,
            case_id,
            audit_id,
            force=force,
            http_caller=http_caller,
        )


def _run_standalone_bid_ai_review_unlocked(
    db: Database,
    library,
    actor_id: str,
    case_id: str,
    audit_id: str,
    *,
    force: bool = False,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> dict[str, Any]:
    """Run on-demand AI review; caller must hold the per-audit in-process lock."""
    store = library.store
    with db._transaction() as conn:
        case_row = _require_case(conn, db, actor_id, case_id, write=True)
        actor = db._actor(conn, actor_id)
        row = conn.execute(
            "SELECT * FROM standalone_bid_audits WHERE case_id = %s AND audit_id = %s",
            (case_id, audit_id),
        ).fetchone()
        if not row:
            raise NotFound("未找到该独立审核版本")
        existing_ai = row.get("ai_review_json")
        if existing_ai and not force:
            return _serialize_audit_version(dict(row), include_detail=True)
        newer_row_for_ai = conn.execute(
            "SELECT 1 AS has_newer FROM standalone_bid_audits WHERE case_id = %s AND version_no > %s LIMIT 1",
            (case_id, row["version_no"]),
        ).fetchone()
        frozen_tender = _resolve_frozen_tender(
            dict(row), case_row, is_latest=(newer_row_for_ai is None)
        )
        company_name, _, _ = _load_company_context(conn, store)

    source_key = row["source_storage_key"]
    source_path = store.resolve(source_key)
    if not source_path.is_file():
        raise FinalBidAiReviewError(404, "final_audit_source_missing", "该版本的终稿原件已不可访问，请重新上传。")
    raw_bytes = source_path.read_bytes()
    orig_name = str(row["original_filename"] or "")
    is_pdf = orig_name.lower().endswith(".pdf") or source_key.lower().endswith(".pdf")
    source_format = "pdf" if is_pdf else "docx"

    pdf_metrics: dict[str, Any] | None = None
    try:
        if is_pdf:
            reader = _load_pdf_with_validation(raw_bytes)
            view, pdf_metrics = _extract_pdf_document_view(raw_bytes, reader)
        else:
            doc, _ = _load_docx_with_rescue(raw_bytes, run_wps=False)
            view = _extract_document_view(doc)
    except FinalBidValidationError as exc:
        raise FinalBidAiReviewError(422, "final_audit_source_unreadable", str(exc)) from exc

    proof_audit = row.get("proof_audit_json") if isinstance(row.get("proof_audit_json"), dict) else {}
    perf_items = (proof_audit.get("performance") or {}).get("items") or []
    quals = proof_audit.get("qualifications") or []
    credits = proof_audit.get("credit_screenshots") or []
    staff = proof_audit.get("personnel") or []
    ocr_recognized = int((proof_audit.get("ocr") or {}).get("recognized_count") or 0)

    # Allow scanned PDFs if intranet OCR extracted meaningful proof/performance text!
    if view.total_chars < 80 and ocr_recognized == 0 and not perf_items:
        raise FinalBidAiReviewError(
            422,
            "final_audit_ai_unreadable_scan",
            "该文件正文不足 80 字且未获取到 OCR 文本，暂无法开展 AI 语义复核；请上传文字版 Word/PDF 或确保已启用 OCR 引擎。",
        )

    bid_digest = _pack_final_bid_digest(view, source_format=source_format)
    tender_criteria = frozen_tender["tender_criteria"] if isinstance(frozen_tender.get("tender_criteria"), dict) else {}
    tender_texts: list[tuple[str, str]] = []
    if tender_criteria.get("reference_digest"):
        tender_texts.append(("招标文件条件摘录", str(tender_criteria["reference_digest"])))
    tender_digest = _extract_targeted_tender_digest(tender_texts)

    # Pass historical performance summaries intact (current bid pricing is strictly redacted & gated below)
    safe_perf_items: list[dict[str, Any]] = []
    for item in perf_items[:15]:
        safe_title = str(item.get("title") or "").strip()
        safe_client = str(item.get("client") or "").strip()
        safe_excerpts = [
            str(ex)[:200]
            for ex in (item.get("redacted_excerpts") or [])[:2]
        ]
        safe_perf_items.append({
            "item_id": item.get("item_id"),
            "title": safe_title,
            "client": safe_client,
            "effective_amount_wan": item.get("effective_amount_wan"),
            "effective_date": item.get("effective_date"),
            "proof_labels": item.get("proof_labels") or [],
            "missing_proof_labels": item.get("missing_proof_labels") or [],
            "rule_verdict": item.get("verdict"),
            "fail_reasons": item.get("fail_reasons") or [],
            "warn_reasons": item.get("warn_reasons") or [],
            "locations": (item.get("locations") or [])[:2],
            "excerpts": safe_excerpts,
        })

    include_perf_dim = bool(safe_perf_items or quals or credits or staff or (tender_criteria.get("performance_requirements") or {}).get("has_requirement"))
    report_json = row.get("report_json") or {}
    if not isinstance(report_json, dict):
        report_json = {}
    report_context = report_json.get("context") if isinstance(report_json.get("context"), dict) else {}
    row_deadline = row.get("bid_deadline_date")
    if isinstance(row_deadline, datetime):
        effective_bid_deadline = row_deadline.date().isoformat()
    elif isinstance(row_deadline, date):
        effective_bid_deadline = row_deadline.isoformat()
    elif row_deadline:
        effective_bid_deadline = str(row_deadline)
    else:
        raw_ctx_deadline = report_context.get("bid_deadline")
        effective_bid_deadline = str(raw_ctx_deadline) if raw_ctx_deadline else None
    det_findings = report_json.get("findings") or []
    safe_blockers = []
    for f in det_findings:
        if f.get("severity") != "blocker":
            continue
        if f.get("check_id") == "pricing_and_arithmetic":
            title_safe = "报价/限价/算术异常（真实金额已本地脱敏，由确定性规则核验）"
        else:
            title_safe, _ = redact_bid_pricing_text(str(f.get("title") or ""), in_pricing_section=False)
        loc_safe, _ = redact_bid_pricing_text(str(f.get("location") or ""), in_pricing_section=False)
        safe_blockers.append({"check_id": f.get("check_id"), "title": title_safe, "location": loc_safe})
        if len(safe_blockers) >= 12:
            break

    payload: dict[str, Any] = {
        "project_context": {
            "project_name": case_row["title"],
            "bidder_company_name": frozen_tender.get("company_name_hint") or company_name or "",
            "tender_code": tender_criteria.get("tender_code"),
            "bid_deadline": effective_bid_deadline or tender_criteria.get("bid_deadline"),
            "final_filename": redact_bid_pricing_text(orig_name, in_pricing_section=False)[0],
            "source_format": source_format,
            "version_no": int(row["version_no"]),
        },
        "deterministic_summary": {
            "overall_status": row["overall_status"],
            "blocker_count": int(row["blocker_count"]),
            "warning_count": int(row["warning_count"]),
            "sample_existing_blockers": safe_blockers,
        },
        "tender_reference": {
            **tender_digest,
            "performance_requirements": tender_criteria.get("performance_requirements") or {},
            "qualification_requirements": tender_criteria.get("qualification_requirements") or {},
            "personnel_requirements": tender_criteria.get("personnel_requirements") or {},
        },
        "proof_ocr_summary": {
            "ocr_status": (proof_audit.get("ocr") or {}).get("status"),
            "ocr_recognized_count": ocr_recognized,
            "performance_items": safe_perf_items,
            "qualifications": [{"doc_label": q.get("doc_label"), "valid_through": q.get("valid_through"), "status": q.get("status")} for q in quals[:12]],
            "credit_screenshots": [{"site": c.get("site"), "query_date": c.get("query_date"), "status": c.get("status")} for c in credits[:10]],
            "personnel": [{"role": p.get("role"), "name": p.get("name"), "status": p.get("status"), "notes": p.get("notes")} for p in staff[:12]],
        },
        "final_bid": {
            **bid_digest,
            "pdf_page_composition": (
                {
                    "page_count": pdf_metrics["page_count"],
                    "text_pages": pdf_metrics["text_pages"],
                    "scanned_pages": pdf_metrics["scanned_pages"],
                }
                if pdf_metrics
                else None
            ),
        },
    }

    # Mandatory pre-flight zero-leak pricing gate on current bid prices
    verify_no_bid_pricing_leaked(payload, report_json.get("pricing"))

    review_id = uuid4().hex
    parsed, call_meta = _call_deepseek_once(
        library,
        project_id=case_id,
        audit_id=audit_id,
        review_id=review_id,
        payload=payload,
        include_performance_dim=include_perf_dim,
        capture_prefix_override=f"standalone-audits/{case_id}/{audit_id}/ai",
        http_caller=http_caller,
    )

    severity_rank = {"high": 0, "medium": 1, "low": 2}
    sorted_findings = sorted(parsed.findings, key=lambda item: severity_rank.get(item.severity, 9))
    dimensions = _normalize_dimension_summaries(
        parsed.dimension_summaries,
        sorted_findings,
        include_performance_dim=include_perf_dim,
    )
    finding_dicts = [
        {
            "finding_id": f"ai_{idx:02d}",
            "dimension": f.dimension,
            "dimension_label": AI_DIMENSION_LABEL_MAP.get(f.dimension, f.dimension),
            "severity": f.severity,
            "title": f.title.strip(),
            "location": f.location.strip(),
            "evidence_quote": f.evidence_quote.strip(),
            "tender_reference": f.tender_reference.strip(),
            "analysis": f.analysis.strip(),
            "suggestion": f.suggestion.strip(),
        }
        for idx, f in enumerate(sorted_findings, 1)
    ]
    high_cnt = sum(1 for item in finding_dicts if item["severity"] == "high")
    med_cnt = sum(1 for item in finding_dicts if item["severity"] == "medium")
    low_cnt = sum(1 for item in finding_dicts if item["severity"] == "low")
    risk_level = parsed.risk_level
    if high_cnt > 0:
        risk_level = "high"
    elif med_cnt > 0 and risk_level == "low":
        risk_level = "medium"

    stats = bid_digest["stats"]
    scanned_pages_count = int((pdf_metrics or {}).get("scanned_pages") or ocr_recognized)
    coverage_parts: list[str] = []
    pct = round(stats["coverage_ratio"] * 100)
    coverage_parts.append(
        f"本次送审终稿正文与关键表共 {stats['sent_chars']:,} 字（占全文约 {pct}%，共 {stats['chapters_total']} 章 / 抽审 {stats['tables_sent']} 张关键表）"
    )
    if pdf_metrics and pdf_metrics.get("scanned_pages", 0) > 0:
        coverage_parts.append(f"含 {pdf_metrics['scanned_pages']} 页纯图扫描附件未做文字语义审校")
    if tender_digest["available"]:
        coverage_parts.append(f"已对照本项目招标摘录 {tender_digest['sent_chars']:,} 字")
    else:
        coverage_parts.append("本项目尚未上传可提取文字的招标原件，本次主要基于终稿内部前后一致性复核")
    auto_coverage = "；".join(coverage_parts) + "。"
    model_cov = (parsed.coverage_note or "").strip()
    final_coverage_note = f"{auto_coverage} {model_cov}".strip() if model_cov and model_cov not in auto_coverage else auto_coverage

    ai_record = {
        "schema_version": AI_REVIEW_SCHEMA_VERSION,
        "review_id": review_id,
        "status": "completed",
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "reviewed_by": actor["user_id"],
        "reviewed_by_username": actor["username"],
        "model": call_meta["model"],
        "provider": call_meta["provider"],
        "thinking_mode": call_meta["thinking_mode"],
        "reasoning_effort": call_meta["reasoning_effort"],
        "duration_ms": call_meta["duration_ms"],
        "risk_level": risk_level,
        "overall_assessment": parsed.overall_assessment.strip(),
        "counts": {"total": len(finding_dicts), "high": high_cnt, "medium": med_cnt, "low": low_cnt},
        "dimensions": dimensions,
        "findings": finding_dicts,
        "usage": call_meta["usage"],
        "billing_cny": call_meta["billing_cny"],
        "coverage": {
            **stats,
            "tender_available": bool(tender_digest["available"]),
            "tender_sent_chars": tender_digest["sent_chars"],
            "scanned_pages": scanned_pages_count,
            "note": final_coverage_note,
        },
        "pricing_redaction": {
            "enabled": True,
            "preflight_verified": True,
            "masked_items_count": int(stats.get("pricing_masked_items") or 0),
            "masked_pricing_tables": int(stats.get("pricing_masked_tables") or 0),
            "note": "已对识别出的报价金额与个人敏感信息执行本地脱敏检查，外发前请人工确认文件符合脱敏要求。",
        },
        "disclaimer": "AI 语义深度复核仅作人工交标前辅助提醒，不替代正式资格认定、评标规则核算或人工签署终审。",
    }

    with db._transaction() as conn:
        _require_case(conn, db, actor_id, case_id, write=True)
        locked_ai_row = conn.execute(
            "SELECT * FROM standalone_bid_audits WHERE audit_id = %s FOR UPDATE",
            (audit_id,),
        ).fetchone()
        if not locked_ai_row:
            raise NotFound("未找到该独立审核版本")
        existing_locked_ai = locked_ai_row.get("ai_review_json")
        if existing_locked_ai and not force:
            if isinstance(existing_locked_ai, str):
                try:
                    existing_locked_ai = json.loads(existing_locked_ai)
                except Exception:
                    pass
            preserved_row = dict(row)
            preserved_row["ai_review_json"] = existing_locked_ai
            return _serialize_audit_version(preserved_row, include_detail=True)
        updated = conn.execute(
            """UPDATE standalone_bid_audits
                  SET ai_review_json = %s::jsonb
                WHERE case_id = %s AND audit_id = %s
                RETURNING *""",
            (json.dumps(ai_record, ensure_ascii=False), case_id, audit_id),
        ).fetchone()
        if not updated:
            raise NotFound("未找到该独立审核版本")
        db._audit(
            conn,
            "standalone_audit.ai_reviewed",
            actor_id=actor_id,
            provenance={
                "case_id": case_id,
                "audit_id": audit_id,
                "review_id": review_id,
                "risk_level": risk_level,
                "finding_count": len(finding_dicts),
                "actual_cost_cny": (call_meta.get("billing_cny") or {}).get("actual_cost_cny"),
            },
        )
    return _serialize_audit_version(dict(updated), include_detail=True)
