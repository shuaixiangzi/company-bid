"""Semantic tender-bundle file role classification shared with standalone audit taxonomy.

Classifies uploaded tender files by actual extracted/OCR'd content into 5 roles:
  - tender_main: formal procurement / tender primary document
  - tender_boq: official bill of quantities / pricing schedule / ceiling sheet
  - tender_supplement: technical spec, addendum/clarification, drawings, contract attachments
  - non_tender_internal: internal review/approval forms (excluded from tender indexing)
  - suspected_unrelated: files from another project / unrelated uploads (excluded + surfaced as warning)

Zero filename regex heuristics: relies on actual file content via a single bounded LLM call
in live ``deepseek`` mode (with content-addressed disk caching and fail-open structural fallback).
"""

from __future__ import annotations

from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable, Literal
from urllib.error import HTTPError, URLError

from pydantic import BaseModel, Field, ValidationError

from .. import provider
from ..storage import atomic_json, digest, json_bytes

_LOGGER = logging.getLogger(__name__)

CLASSIFIER_PROMPT_VERSION = "tender-file-roles.v1"
TENDER_FILE_ROLES = (
    "tender_main",
    "tender_boq",
    "tender_supplement",
    "non_tender_internal",
    "suspected_unrelated",
)
EXCLUDED_TENDER_ROLES = frozenset({"non_tender_internal", "suspected_unrelated"})
_PRIMARY_FORMATS = frozenset({"pdf", "docx"})


class TenderBundleFileRoleItem(BaseModel):
    source_id: str = Field(..., min_length=1, max_length=160)
    filename: str = Field(default="", max_length=240)
    role: Literal[
        "tender_main",
        "tender_boq",
        "tender_supplement",
        "non_tender_internal",
        "suspected_unrelated",
    ]
    reason: str = Field(default="", max_length=200)


class TenderBundleFileRolesOutput(BaseModel):
    file_roles: list[TenderBundleFileRoleItem] = Field(default_factory=list)


_SYSTEM_INSTRUCTIONS = (
    "你是资深中国工程/服务类招投标文件审查专家。请仅根据每份文件的实际正文摘录（不要只看文件名），"
    "对本次上传的招标文件包中每一份文件进行 5 类语义角色分类，输出严格符合下方 JSON Schema 的单个 JSON 对象：\n"
    "- `tender_main`：正式招标/采购/询比/比选/磋商主文件（通常含采购公告、供应商须知、评审办法、响应文件格式等核心主体）；\n"
    "- `tender_boq`：属于本项目的正式工程量清单、报价表、开标一览表或最高限价表；\n"
    "- `tender_supplement`：属于本项目的正式技术规范书/技术方案、补遗答疑澄清、合同附件、随附响应表式或图纸说明；\n"
    "- `non_tender_internal`：非招标条件的内部过程底稿（如公司内部投标审批表、会签单、终审汇总签字表、评标签到空白底稿），"
    "绝不将正常招标文件或技术规范/报价表误判为此类；\n"
    "- `suspected_unrelated`：项目名称、项目编号、采购人或工程地点与主招标文件明显冲突、疑似误上传的其他项目文件或无关文件"
    "（必须在 `reason` 写明具体项目冲突点；若无法确认冲突，宁可归入 `tender_supplement` 交后续核对，严禁误杀本项目附件）。\n"
    "分类规则：\n"
    "1. `file_roles` 必须覆盖输入的每一份文件，并原样回填对应的 `source_id` 与 `filename`。\n"
    "2. 若有多份文件，至少应有 1 份 PDF 或 DOCX 标为 `tender_main`（XLSX 表格只能是 `tender_boq`/`tender_supplement` 或排除类，不能作为 `tender_main`）。\n"
    "3. `is_embedded: true` 表示从父 PDF 内嵌拆出的附件（通常为开标一览表、独立响应格式或完整 Word 招标正文，请按正文内容如实归类）。\n"
    "请严格按以下 JSON Schema 输出单个 JSON 对象：\n"
    + json.dumps(TenderBundleFileRolesOutput.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
)


def _compact_excerpt(text: str, max_chars: int = 1200) -> str:
    cleaned = re.sub(r"[ \t]+", " ", str(text or ""))
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars] + "…"


def extract_pdf_head_excerpt(path: Path, ocr_records: list[dict] | None = None, *, max_pages: int = 3, max_chars: int = 1200) -> tuple[str, int]:
    """Read native + OCR text from the first few pages of a PDF without triggering new OCR."""
    import pypdfium2 as pdfium

    ocr_by_page = {
        int(rec["page"]): str(rec.get("text") or "")
        for rec in (ocr_records or ())
        if isinstance(rec, dict) and isinstance(rec.get("page"), int)
    }
    chunks: list[str] = []
    readable_pages = 0
    total_pages = 0
    try:
        with pdfium.PdfDocument(str(path)) as doc:
            total_pages = len(doc)
            for idx in range(total_pages):
                pno = idx + 1
                page_txt = ocr_by_page.get(pno, "").strip()
                if not page_txt:
                    page = doc[idx]
                    try:
                        tp = page.get_textpage()
                        try:
                            page_txt = tp.get_text_bounded().strip()
                        finally:
                            tp.close()
                    finally:
                        page.close()
                if page_txt:
                    readable_pages += 1
                    if len(chunks) < max_pages and sum(len(c) for c in chunks) < max_chars + 200:
                        chunks.append(f"[第{pno}页]\n{page_txt[:600]}")
    except Exception:
        return "", 0
    return _compact_excerpt("\n".join(chunks), max_chars=max_chars), max(readable_pages, total_pages)


def extract_docx_head_excerpt(path: Path, *, max_blocks: int = 30, max_chars: int = 1200) -> tuple[str, int]:
    """Read opening paragraphs and table headers from a DOCX file."""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    chunks: list[str] = []
    total_blocks = 0
    try:
        doc = Document(str(path))
        for node in doc.element.body:
            if node.tag == qn("w:p"):
                total_blocks += 1
                if total_blocks <= max_blocks:
                    txt = Paragraph(node, doc).text.strip()
                    if txt:
                        chunks.append(txt[:300])
            elif node.tag == qn("w:tbl"):
                total_blocks += 1
                if total_blocks <= max_blocks:
                    tbl = Table(node, doc)
                    rows_txt = []
                    for r in tbl.rows[:3]:
                        cells = [c.text.strip()[:40] for c in r.cells[:8] if c.text.strip()]
                        if cells:
                            rows_txt.append(" | ".join(cells))
                    if rows_txt:
                        chunks.append("[表格] " + " / ".join(rows_txt))
    except Exception:
        return "", 0
    return _compact_excerpt("\n".join(chunks), max_chars=max_chars), total_blocks


def extract_xlsx_head_excerpt(path: Path, *, max_chars: int = 1200) -> tuple[str, int]:
    """Read sheet names and opening rows from an official tender XLSX workbook."""
    from ..tender_xlsx import read_workbook

    try:
        sheets = read_workbook(path.read_bytes())
    except Exception:
        return "", 0
    chunks: list[str] = []
    for tab in sheets[:8]:
        lines = [f"[工作表：{tab.get('name', '')}，{tab.get('row_count', 0)}行×{tab.get('column_count', 0)}列]"]
        for row in (tab.get("rows") or [])[:4]:
            vals = [str(c.get("value") or "").strip()[:36] for c in (row.get("cells") or [])[:8] if str(c.get("value") or "").strip()]
            if vals:
                lines.append(" | ".join(vals))
        chunks.append("\n".join(lines))
    return _compact_excerpt("\n".join(chunks), max_chars=max_chars), len(sheets)


def _structural_fallback(files: list[dict[str, Any]], *, source_label: str) -> dict[str, Any]:
    """Deterministic, zero-regex structural fallback when offline or LLM classification is unavailable."""
    if not files:
        return {
            "schema_version": CLASSIFIER_PROMPT_VERSION,
            "classification_source": source_label,
            "main_source_id": None,
            "file_roles": [],
            "excluded_source_ids": [],
        }
    candidates = [f for f in files if f.get("format") in _PRIMARY_FORMATS]
    top_level = [f for f in candidates if not f.get("is_embedded")]
    pool = top_level or candidates
    main_id = None
    if pool:
        best = max(
            enumerate(pool),
            key=lambda pair: (int(pair[1].get("readable_units") or 0), -pair[0]),
        )[1]
        main_id = best["source_id"]
    roles = []
    for f in files:
        sid = f["source_id"]
        if sid == main_id:
            role = "tender_main"
            reason = "单份上传文件" if len(files) == 1 else "离线/兜底按内容体量选取主文件"
        elif f.get("format") == "xlsx":
            role = "tender_boq"
            reason = "官方招标表格附件"
        else:
            role = "tender_supplement"
            reason = "招标随附文件"
        roles.append({
            "source_id": sid,
            "filename": str(f.get("filename") or ""),
            "role": role,
            "reason": reason,
        })
    return {
        "schema_version": CLASSIFIER_PROMPT_VERSION,
        "classification_source": source_label,
        "main_source_id": main_id,
        "file_roles": roles,
        "excluded_source_ids": [],
    }


def _reconcile_roles(files: list[dict[str, Any]], raw_items: list[TenderBundleFileRoleItem], *, source_label: str) -> dict[str, Any]:
    """Normalize LLM output and enforce safety invariants (always preserve >=1 active primary file)."""
    by_sid = {item.source_id: item for item in raw_items}
    by_fname = {item.filename: item for item in raw_items if item.filename}
    file_by_sid = {f["source_id"]: f for f in files}

    normalized: list[dict[str, Any]] = []
    for f in files:
        sid = f["source_id"]
        fname = str(f.get("filename") or "")
        matched = by_sid.get(sid) or by_fname.get(fname)
        if matched is not None:
            role = matched.role
            reason = matched.reason.strip()[:200]
        else:
            role = "tender_boq" if f.get("format") == "xlsx" else "tender_supplement"
            reason = "未在分类结果中显式列出，保守按招标附件保留"
        if role == "tender_main" and f.get("format") not in _PRIMARY_FORMATS:
            role = "tender_boq"
            reason = (reason + "（表格附件按清单保留）")[:200]
        normalized.append({
            "source_id": sid,
            "filename": fname,
            "role": role,
            "reason": reason,
        })

    # If a parent PDF was excluded as non_tender_internal / suspected_unrelated,
    # exclude its embedded children too unless the child itself was explicitly classified as tender_main.
    role_map = {entry["source_id"]: entry for entry in normalized}
    for f in files:
        pid = f.get("parent_id")
        if pid and pid in role_map and role_map[pid]["role"] in EXCLUDED_TENDER_ROLES:
            child = role_map[f["source_id"]]
            if child["role"] != "tender_main":
                child["role"] = role_map[pid]["role"]
                child["reason"] = f"所属父文件已隔离：{role_map[pid]['reason']}"[:200]

    # Safety invariant: never exclude ALL PDF/DOCX files; ensure at least one active primary file exists.
    active_primary = [
        entry for entry in normalized
        if entry["role"] not in EXCLUDED_TENDER_ROLES and file_by_sid[entry["source_id"]].get("format") in _PRIMARY_FORMATS
    ]
    if not active_primary:
        fallback = _structural_fallback(files, source_label="fallback_all_excluded_guard")
        return fallback

    main_candidates = [entry for entry in active_primary if entry["role"] == "tender_main"]
    if main_candidates:
        # Prefer top-level (non-embedded) tender_main when multiple files are marked tender_main
        non_emb = [entry for entry in main_candidates if not file_by_sid[entry["source_id"]].get("is_embedded")]
        chosen = (non_emb or main_candidates)[0]
        main_source_id = chosen["source_id"]
    else:
        non_emb = [entry for entry in active_primary if not file_by_sid[entry["source_id"]].get("is_embedded")]
        pool = non_emb or active_primary
        chosen = max(
            enumerate(pool),
            key=lambda pair: (int(file_by_sid[pair[1]["source_id"]].get("readable_units") or 0), -pair[0]),
        )[1]
        chosen["role"] = "tender_main"
        main_source_id = chosen["source_id"]

    excluded_ids = [entry["source_id"] for entry in normalized if entry["role"] in EXCLUDED_TENDER_ROLES]
    return {
        "schema_version": CLASSIFIER_PROMPT_VERSION,
        "classification_source": source_label,
        "main_source_id": main_source_id,
        "file_roles": normalized,
        "excluded_source_ids": excluded_ids,
    }


def _parse_json_object(raw_content: str) -> dict[str, Any]:
    text = (raw_content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


_CLASSIFIER_CHAT_CONFIG = provider.ChatConfig(
    endpoint=provider.DEEPSEEK_DIRECT_ENDPOINT,
    model=provider.DEEPSEEK_DIRECT_MODEL,
)
_CLASSIFIER_TIMEOUT_SECONDS = 30
_CLASSIFIER_MAX_OUTPUT_TOKENS = 1500
_CLASSIFIER_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _zero_usage() -> dict[str, Any]:
    return {
        "provider_calls": 0,
        "known_usage_calls": 0,
        "unknown_usage_calls": 0,
        "estimated_cost_usd": "0",
        "known_usage_cost_estimate_usd": "0",
        "unknown_reserved_usd": "0",
        "reserved_upper_usd": "0",
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


def _reserved_usage(upper_usd, *, known_cost=None, input_tokens=0, output_tokens=0, total_tokens=0, cny=None) -> dict[str, Any]:
    from ..deepseek_pricing import DEEPSEEK_PRICING_SOURCE, legacy_usd_to_peak_cny

    upper_cny = legacy_usd_to_peak_cny(upper_usd)
    if upper_cny is None:
        raise provider.ProviderFailure("SEMI_FINISHED_TENDER_FILE_ROLES_BILLING_REQUIRED")
    if known_cost is None:
        return {
            "provider_calls": 1,
            "known_usage_calls": 0,
            "unknown_usage_calls": 1,
            "estimated_cost_usd": str(upper_usd),
            "known_usage_cost_estimate_usd": "0",
            "unknown_reserved_usd": str(upper_usd),
            "reserved_upper_usd": str(upper_usd),
            "input_tokens": int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "total_tokens": int(total_tokens or 0),
            "estimated_cost_cny": str(upper_cny),
            "known_usage_cost_cny": "0",
            "peak_list_cost_cny": str(upper_cny),
            "off_peak_saved_cny": "0",
            "cache_saved_cny": "0",
            "peak_calls": 0,
            "off_peak_calls": 0,
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "pricing_basis": "legacy_peak_conversion",
            "pricing_source": DEEPSEEK_PRICING_SOURCE,
            "currency": "CNY",
        }
    if cny is None:
        converted = legacy_usd_to_peak_cny(known_cost)
        if converted is None:
            raise provider.ProviderFailure("SEMI_FINISHED_TENDER_FILE_ROLES_BILLING_REQUIRED")
        cny = {
            "actual_cost_cny": converted,
            "peak_cost_cny": converted,
            "off_peak_saved_cny": 0,
            "cache_saved_cny": 0,
            "pricing_tier": "peak",
            "cache_hit_tokens": 0,
            "cache_miss_tokens": 0,
            "output_tokens": int(output_tokens),
        }
        basis = "legacy_peak_conversion"
    else:
        basis = "deepseek_official_cny_with_discounts"
    return {
        "provider_calls": 1,
        "known_usage_calls": 1,
        "unknown_usage_calls": 0,
        "estimated_cost_usd": str(known_cost),
        "known_usage_cost_estimate_usd": str(known_cost),
        "unknown_reserved_usd": "0",
        "reserved_upper_usd": str(upper_usd),
        "input_tokens": int(input_tokens),
        "output_tokens": int(cny["output_tokens"]),
        "total_tokens": int(total_tokens),
        "estimated_cost_cny": str(cny["actual_cost_cny"]),
        "known_usage_cost_cny": str(cny["actual_cost_cny"]),
        "peak_list_cost_cny": str(cny["peak_cost_cny"]),
        "off_peak_saved_cny": str(cny["off_peak_saved_cny"]),
        "cache_saved_cny": str(cny["cache_saved_cny"]),
        "peak_calls": 1 if cny["pricing_tier"] == "peak" else 0,
        "off_peak_calls": 1 if cny["pricing_tier"] == "off_peak" else 0,
        "cache_hit_tokens": int(cny["cache_hit_tokens"]),
        "cache_miss_tokens": int(cny["cache_miss_tokens"]),
        "pricing_basis": basis,
        "pricing_source": DEEPSEEK_PRICING_SOURCE,
        "currency": "CNY",
    }


def _write_usage(usage_out: dict[str, Any] | None, usage: dict[str, Any]) -> None:
    if usage_out is not None:
        usage_out.clear()
        usage_out.update(usage)


def _classifier_call_limits(ctx) -> tuple[int, str]:
    config = getattr(ctx, "execution_config", None)
    platform_budget = config.get("platform_budget") if isinstance(config, dict) else None
    if isinstance(platform_budget, dict) and "max_model_calls" in platform_budget and "max_estimated_usd" in platform_budget:
        return platform_budget["max_model_calls"], str(platform_budget["max_estimated_usd"])
    from .quotas import RunBudget

    defaults = RunBudget()
    return defaults.max_model_calls, str(defaults.max_estimated_usd)


def _capture_classifier_failure(ctx, call_id: str, attempt: int, secret: str, payload: dict[str, Any]) -> None:
    captured = ctx.capture(
        f"failure-{call_id}-{attempt}",
        provider.redact_secret({
            "status": "failed",
            "call_id": call_id,
            "call_attempt": attempt,
            **payload,
        }, secret),
    )
    if isinstance(captured, dict) and captured.get("status") == "write_failed":
        raise provider.ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")


def _span_attributes(span, metadata: dict[str, Any]) -> None:
    try:
        from ..observability import safe_metadata

        span.set_attributes(safe_metadata(metadata))
    except Exception:
        pass


def _span_error(span, code: str) -> None:
    try:
        from opentelemetry.trace import Status, StatusCode

        span.set_status(Status(StatusCode.ERROR, code))
    except Exception:
        pass


def _billed_classifier_call(ctx, guard, request_body: dict[str, Any], secret: str):
    """Run the single classifier request through platform budget/transport controls.

    Returns ``(parsed_output | None, usage_summary, fallback_code | None)``.
    Platform budget, ledger, diagnostics, integrity and lease failures are raised.
    """
    from decimal import Decimal
    import time
    from uuid import uuid4

    from ..runtime import _valid_usage, usage_cost_estimate
    from .quotas import work_slot

    endpoint = provider.DEEPSEEK_DIRECT_ENDPOINT
    input_rate = _CLASSIFIER_CHAT_CONFIG.input_usd_per_million
    output_rate = _CLASSIFIER_CHAT_CONFIG.output_usd_per_million
    max_output_tokens = int(request_body.get("max_tokens") or _CLASSIFIER_MAX_OUTPUT_TOKENS)
    max_input_tokens = len(json.dumps(request_body, ensure_ascii=False).encode("utf-8")) + 2048
    upper_usd = usage_cost_estimate(max_input_tokens, max_output_tokens, input_rate, output_rate)
    call_id = uuid4().hex
    attempt = 1
    input_hash = provider.digest(request_body)
    max_calls, max_usd = _classifier_call_limits(ctx)
    call_guard = guard or (lambda: None)
    metadata: dict[str, Any] = {
        "call_id": call_id,
        "call_attempt": attempt,
        "provider": "chat_completions",
        "operation": "tender_file_roles",
        "model": provider.DEEPSEEK_DIRECT_MODEL,
        "prompt_version": CLASSIFIER_PROMPT_VERSION,
        "input_hash": input_hash,
        "usage_status": "unknown",
    }
    usage = _reserved_usage(upper_usd)

    with work_slot("model", ctx=ctx, check=call_guard) as slot:
        call_guard()
        captured = ctx.capture(f"request-{call_id}-{attempt}", provider.redact_secret(request_body, secret))
        if isinstance(captured, dict) and captured.get("status") == "write_failed":
            raise provider.ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")
        ctx.reserve_call(
            call_id,
            attempt,
            upper_usd,
            max_usd,
            max_calls,
            input_usd_per_million=input_rate,
            output_usd_per_million=output_rate,
            input_hash=input_hash,
            call_kind="model",
        )
        started = time.monotonic()
        request_time = time.time()
        with ctx.call_span(metadata) as span:
            metadata.update(
                trace_id=format(span.get_span_context().trace_id, "032x"),
                span_id=format(span.get_span_context().span_id, "016x"),
            )
            ctx.call_event("call.started", metadata)
            call_guard()
            try:
                raw_bytes = slot.transport(
                    call_id,
                    attempt,
                    provider.http_request,
                    endpoint,
                    request_body,
                    secret,
                    slot.timeout(_CLASSIFIER_TIMEOUT_SECONDS),
                )
            except (HTTPError, URLError, TimeoutError, OSError) as error:
                if isinstance(error, HTTPError):
                    code = "PROVIDER_AUTH_FAILED" if error.code in (401, 403) else "PROVIDER_HTTP_ERROR"
                    metadata["http_status"] = error.code
                    try:
                        raw_error = error.read(65537)
                        error_capture = {
                            "http_status": error.code,
                            "body_status": "truncated" if len(raw_error) > 65536 else "captured",
                            "body": raw_error[:65536].decode("utf-8", errors="replace"),
                        }
                    except Exception:
                        error_capture = {"http_status": error.code, "body_status": "unavailable"}
                    captured = ctx.capture(
                        f"response-error-{call_id}-{attempt}",
                        provider.redact_secret(error_capture, secret),
                        partial=error_capture["body_status"] != "captured",
                    )
                    if isinstance(captured, dict) and captured.get("status") == "write_failed":
                        raise provider.ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED") from None
                else:
                    code = "PROVIDER_NETWORK_ERROR"
                    captured = ctx.capture(
                        f"response-error-{call_id}-{attempt}",
                        {
                            "error_code": code,
                            "response_status": "unavailable",
                            "billing_status": "unknown_may_be_charged",
                        },
                        partial=True,
                    )
                    if isinstance(captured, dict) and captured.get("status") == "write_failed":
                        raise provider.ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED") from None
                _capture_classifier_failure(ctx, call_id, attempt, secret, {"error_code": code})
                metadata.update(error_code=code, validation_status="failed",
                                elapsed_ms=round((time.monotonic() - started) * 1000))
                _span_attributes(span, metadata)
                _span_error(span, code)
                ctx.call_event("call.failed", metadata)
                return None, usage, code
            finally:
                slot.release()

            if not isinstance(raw_bytes, bytes):
                _capture_classifier_failure(ctx, call_id, attempt, secret, {"error_code": "PROVIDER_SCHEMA_INVALID"})
                metadata.update(error_code="PROVIDER_SCHEMA_INVALID", validation_status="failed",
                                elapsed_ms=round((time.monotonic() - started) * 1000))
                _span_attributes(span, metadata)
                _span_error(span, "PROVIDER_SCHEMA_INVALID")
                ctx.call_event("call.failed", metadata)
                return None, usage, "PROVIDER_SCHEMA_INVALID"
            if len(raw_bytes) > _CLASSIFIER_MAX_RESPONSE_BYTES:
                _capture_classifier_failure(
                    ctx,
                    call_id,
                    attempt,
                    secret,
                    {
                        "error_code": "PROVIDER_RESPONSE_TOO_LARGE",
                        "body_status": "truncated",
                        "body": raw_bytes[:65536].decode("utf-8", errors="replace"),
                    },
                )
                metadata.update(error_code="PROVIDER_RESPONSE_TOO_LARGE", validation_status="failed",
                                elapsed_ms=round((time.monotonic() - started) * 1000))
                _span_attributes(span, metadata)
                _span_error(span, "PROVIDER_RESPONSE_TOO_LARGE")
                ctx.call_event("call.failed", metadata)
                return None, usage, "PROVIDER_RESPONSE_TOO_LARGE"
            try:
                response = json.loads(raw_bytes)
            except (ValueError, UnicodeError):
                invalid = {
                    "body_status": "invalid_json",
                    "body": raw_bytes[:65536].decode("utf-8", errors="replace"),
                }
                captured = ctx.capture(
                    f"response-error-{call_id}-{attempt}",
                    provider.redact_secret(invalid, secret),
                    partial=len(raw_bytes) > 65536,
                )
                if isinstance(captured, dict) and captured.get("status") == "write_failed":
                    raise provider.ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED") from None
                _capture_classifier_failure(ctx, call_id, attempt, secret, {"error_code": "PROVIDER_SCHEMA_INVALID"})
                metadata.update(error_code="PROVIDER_SCHEMA_INVALID", validation_status="failed",
                                elapsed_ms=round((time.monotonic() - started) * 1000))
                _span_attributes(span, metadata)
                _span_error(span, "PROVIDER_SCHEMA_INVALID")
                ctx.call_event("call.failed", metadata)
                return None, usage, "PROVIDER_SCHEMA_INVALID"
            if not isinstance(response, dict):
                _capture_classifier_failure(ctx, call_id, attempt, secret, {"error_code": "PROVIDER_SCHEMA_INVALID"})
                metadata.update(error_code="PROVIDER_SCHEMA_INVALID", validation_status="failed",
                                elapsed_ms=round((time.monotonic() - started) * 1000))
                _span_attributes(span, metadata)
                _span_error(span, "PROVIDER_SCHEMA_INVALID")
                ctx.call_event("call.failed", metadata)
                return None, usage, "PROVIDER_SCHEMA_INVALID"

            clean = provider.redact_secret(response, secret)
            captured = ctx.capture(f"response-{call_id}-{attempt}", clean)
            if isinstance(captured, dict) and captured.get("status") == "write_failed":
                raise provider.ProviderFailure("DIAGNOSTICS_CAPTURE_FAILED")

            raw_usage = response.get("usage")
            if not isinstance(raw_usage, dict):
                raw_usage = {}

            def _int_value(key: str):
                value = raw_usage.get(key)
                return value if type(value) is int and value >= 0 else None

            input_tokens = _int_value("prompt_tokens")
            output_tokens = _int_value("completion_tokens")
            total_tokens = _int_value("total_tokens")
            metadata["input_tokens"] = input_tokens
            metadata["output_tokens"] = output_tokens
            metadata["total_tokens"] = total_tokens
            usage_known = _valid_usage(input_tokens, output_tokens, total_tokens)
            cny_usage = None
            if usage_known:
                from ..deepseek_pricing import deepseek_cost_cny

                cny_usage = deepseek_cost_cny(
                    raw_usage,
                    model=provider.DEEPSEEK_DIRECT_MODEL,
                    at=request_time,
                )
                usage_known = cny_usage is not None
            metadata["usage_status"] = "known" if usage_known else "unknown"
            response_sha256 = provider.digest(clean)
            metadata["output_hash"] = response_sha256
            if isinstance(clean, dict) and isinstance(clean.get("id"), str):
                metadata["provider_request_id"] = clean["id"]
            if usage_known:
                cost = usage_cost_estimate(input_tokens, output_tokens, input_rate, output_rate)
                if cost <= Decimal("1e308"):
                    metadata["cost"] = float(cost)
                settlement = ctx.settle_call_usage(
                    call_id,
                    attempt,
                    input_tokens,
                    output_tokens,
                    total_tokens,
                    response_sha256=response_sha256,
                )
                if isinstance(settlement, dict) and settlement.get("exceeds_reserved_upper"):
                    raise provider.ProviderFailure("PROVIDER_USAGE_EXCEEDS_RESERVATION")
                settled_cost = cost
                if isinstance(settlement, dict) and settlement.get("known_usage_cost_estimate_usd") is not None:
                    settled_cost = Decimal(str(settlement["known_usage_cost_estimate_usd"]))
                usage = _reserved_usage(
                    upper_usd,
                    known_cost=settled_cost,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    total_tokens=total_tokens,
                    cny=cny_usage,
                )
            else:
                usage = _reserved_usage(upper_usd)

            try:
                choices = clean.get("choices") or []
                content = (((choices or [{}])[0]).get("message") or {}).get("content") or ""
                parsed = TenderBundleFileRolesOutput.model_validate(_parse_json_object(content))
            except (ValueError, TypeError, KeyError, AttributeError, IndexError, ValidationError):
                _capture_classifier_failure(ctx, call_id, attempt, secret, {"error_code": "PROVIDER_SCHEMA_INVALID"})
                metadata.update(error_code="PROVIDER_SCHEMA_INVALID", validation_status="failed",
                                elapsed_ms=round((time.monotonic() - started) * 1000))
                _span_attributes(span, metadata)
                _span_error(span, "PROVIDER_SCHEMA_INVALID")
                ctx.call_event("call.failed", metadata)
                return None, usage, "PROVIDER_SCHEMA_INVALID"

            metadata.update(elapsed_ms=round((time.monotonic() - started) * 1000), validation_status="passed")
            _span_attributes(span, metadata)
            ctx.call_event("call.completed", metadata)
            return parsed, usage, None


def classify_tender_bundle_roles(
    files: list[dict[str, Any]],
    *,
    backend: str,
    credential: Callable[[], str] | None = None,
    cache_dir: Path | None = None,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
    billing_ctx: Any | None = None,
    ctx: Any | None = None,
    guard: Callable[[], None] | None = None,
    usage_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify a frozen tender file bundle semantically using a single cached LLM call."""
    _write_usage(usage_out, _zero_usage())
    if not files:
        return _structural_fallback(files, source_label="empty")
    if len(files) == 1:
        return _structural_fallback(files, source_label="single_file")
    if backend != "deepseek" or (credential is None and http_caller is None):
        return _structural_fallback(files, source_label="structural_fallback")

    bundle_key = digest({
        "version": CLASSIFIER_PROMPT_VERSION,
        "files": [
            {
                "sha256": str(f.get("sha256") or ""),
                "format": str(f.get("format") or ""),
                "is_embedded": bool(f.get("is_embedded")),
                "parent_sha256": str(f.get("parent_sha256") or ""),
            }
            for f in files
        ],
    })
    cache_path = (cache_dir / f"{bundle_key[:32]}.json") if cache_dir is not None else None
    if cache_path is not None and cache_path.is_file():
        try:
            cached_raw = json.loads(cache_path.read_text(encoding="utf-8"))
            parsed_cached = TenderBundleFileRolesOutput.model_validate(cached_raw)
            # Remap cached roles by sha256 so source_id changes across runs still bind accurately
            by_sha = {
                str(r.get("sha256") or ""): r
                for r in (cached_raw.get("by_sha256") or [])
                if isinstance(r, dict) and r.get("sha256")
            }
            if by_sha:
                remapped = [
                    TenderBundleFileRoleItem(
                        source_id=f["source_id"],
                        filename=str(f.get("filename") or ""),
                        role=by_sha[f["sha256"]]["role"],
                        reason=str(by_sha[f["sha256"]].get("reason") or ""),
                    )
                    for f in files
                    if f.get("sha256") in by_sha
                ]
                return _reconcile_roles(files, remapped, source_label="llm_cached")
            return _reconcile_roles(files, parsed_cached.file_roles, source_label="llm_cached")
        except (OSError, ValueError, TypeError, ValidationError, KeyError):
            pass

    active_ctx = billing_ctx if billing_ctx is not None else ctx
    if http_caller is None:
        if active_ctx is None:
            return _structural_fallback(files, source_label="fallback_no_billing")
        required = ("reserve_call", "settle_call_usage", "capture", "call_span", "call_event")
        if any(not callable(getattr(active_ctx, name, None)) for name in required):
            raise provider.ProviderFailure("SEMI_FINISHED_TENDER_FILE_ROLES_BILLING_REQUIRED")
        if guard is not None and not callable(guard):
            raise provider.ProviderFailure("SEMI_FINISHED_TENDER_FILE_ROLES_BILLING_REQUIRED")

    try:
        secret = "test-mock-secret" if http_caller is not None else credential()
    except Exception:
        return _structural_fallback(files, source_label="fallback_no_credential")
    if not isinstance(secret, str) or not secret:
        return _structural_fallback(files, source_label="fallback_no_credential")

    payload_files = [
        {
            "source_id": f["source_id"],
            "filename": str(f.get("filename") or ""),
            "format": str(f.get("format") or ""),
            "is_embedded": bool(f.get("is_embedded")),
            "readable_units": int(f.get("readable_units") or 0),
            "head_excerpt": _compact_excerpt(str(f.get("head_excerpt") or ""), max_chars=1200),
        }
        for f in files
    ]
    user_payload = json.dumps({"files": payload_files}, ensure_ascii=False)
    if secret in user_payload:
        return _structural_fallback(files, source_label="fallback_secret_guard")

    request_body: dict[str, Any] = {
        "model": provider.DEEPSEEK_DIRECT_MODEL,
        "messages": [
            {"role": "system", "content": _SYSTEM_INSTRUCTIONS},
            {"role": "user", "content": user_payload},
        ],
        "temperature": 0.0,
        "max_tokens": _CLASSIFIER_MAX_OUTPUT_TOKENS,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
    }
    if http_caller is not None:
        try:
            raw_bytes = http_caller(provider.DEEPSEEK_DIRECT_ENDPOINT, request_body, secret, _CLASSIFIER_TIMEOUT_SECONDS)
            envelope = json.loads(raw_bytes.decode("utf-8"))
            content = (((envelope.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
            parsed = TenderBundleFileRolesOutput.model_validate(_parse_json_object(content))
        except (HTTPError, URLError, TimeoutError, OSError, ValueError, TypeError, ValidationError,
                KeyError, AttributeError, IndexError) as exc:
            _LOGGER.warning("Tender bundle file_roles classification fell back (%s).", type(exc).__name__)
            return _structural_fallback(files, source_label="fallback_after_error")
    else:
        parsed, usage, fallback_code = _billed_classifier_call(active_ctx, guard, request_body, secret)
        _write_usage(usage_out, usage)
        if fallback_code is not None:
            _LOGGER.warning("Tender bundle file_roles classification fell back (%s).", fallback_code)
            return _structural_fallback(files, source_label="fallback_after_error")

    result = _reconcile_roles(files, parsed.file_roles, source_label="llm")
    if cache_path is not None:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            sha_by_sid = {f["source_id"]: str(f.get("sha256") or "") for f in files}
            cache_payload = {
                "file_roles": result["file_roles"],
                "by_sha256": [
                    {
                        "sha256": sha_by_sid.get(item["source_id"], ""),
                        "role": item["role"],
                        "reason": item["reason"],
                    }
                    for item in result["file_roles"]
                ],
            }
            atomic_json(cache_path, cache_payload)
        except OSError:
            pass
    return result
