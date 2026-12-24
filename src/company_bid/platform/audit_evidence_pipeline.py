"""Unified DocumentManifest, Bounded 1-Hop Evidence Toolkit, and Split-Track Fast Arbiters.

Architectural replacement for fragmented regex table-routing, single-source OCR heuristics,
unverified deterministic regex blockers, and keyword-based cross-module dedupe patches in
Standalone Final Bid Audit (`成品审标`).

Design contracts:
1. Single-pass DocumentManifest for BOTH DOCX and PDF bids (XML `<w:tc>`-clean tables,
   unified chapter/section spans, physical image sequence, and real tender PDF/DOCX/XLSX index).
2. Strict Dual-Track Privacy Isolation:
   - Business track (`mode="business"`): NEVER exposes bid pricing amounts; pricing tables
     return non-empty handoff roadsigns (`已移交独立匿名报价专窗核验，并非空白`) and every
     outgoing payload passes `verify_no_bid_pricing_leaked`.
   - Anonymous pricing track (`mode="pricing"`): NEVER exposes bidder/project/buyer/person
     identity or PII; every outgoing payload passes `verify_no_identity_leaked_in_pricing_payload`.
3. Bounded 1-Hop Evidence Execution:
   - 6 whitelisted read-only actions (`read_bid_section`, `read_bid_table`, `search_tender`,
     `read_tender_pages`, `read_adjacent_images`, `inspect_image_vision`).
   - Strictly BLIND heterogeneous visual re-verification (never leaks bid-claimed text into the
     vision prompt; automatically routes to an independent 2nd vision engine such as DashScope
     `qwen3.5-ocr` or zoomed-crop fallback to defeat single-model font echo chambers).
   - Hard caps: max 1 hop, max 12/6 requests per track, max 6 blind vision re-checks per audit,
     zero automatic retries on vision re-checks.
4. Split-Track Arbiters with Absolute Semantic Enums:
   - Business Arbiter (`thinking=enabled`, low effort) applies the 4 Constitutions (Blocker Veto
     Gate, E-Bid Signing Merge to <=1 info, Blind Evidence Verification & `*`-mask rule, Zero
     Duplicate / Drop Passed) and digests 1-hop fetched evidence.
   - Anonymous Pricing Arbiter overturns false local deterministic regex blockers/warnings via
     absolute ID-indexed verdicts (`confirmed_defect` / `downgraded_info` /
     `false_positive_dismissed` / `merged_duplicate`), eliminating R1->R2 polarity flips.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import logging
import re
from time import perf_counter
from typing import Any, Callable, Literal
import urllib.error
import urllib.request
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from pypdf import PdfReader

from ..dashscope_retrieval import resolve_dashscope_api_key
from ..deepseek_pricing import DEEPSEEK_PRICING_SOURCE, deepseek_cost_cny
from .. import provider
from ..storage import LocalStore
from .archive_assistant_provider import ArchiveAssistantError, admit, finish, model_cost
from .audit_harness_tools import (
    AuditToolRequest,
    compute_table_op,
    render_pdf_page_bytes,
    rotate_and_crop_image,
)
from .dashscope_ocr import (
    _default_transport as _dashscope_default_transport,
    _estimate_ocr_cny as _estimate_dashscope_ocr_cny,
    dashscope_ocr_endpoint,
    dashscope_ocr_model,
    dashscope_ocr_status,
)
from .final_bid_ai_review import (
    _is_non_pricing_form_table,
    redact_bid_pricing_text,
    verify_no_bid_pricing_leaked,
)
from .final_bid_audit import _iter_unique_row_cells, _norm

logger = logging.getLogger(__name__)

EVIDENCE_PIPELINE_SCHEMA_VERSION = "audit_evidence_pipeline.v1"
MAX_BUSINESS_EVIDENCE_REQUESTS = 12
MAX_PRICING_EVIDENCE_REQUESTS = 6
MAX_BLIND_VISION_RECHECKS = 6
MAX_TENDER_PAGES_PER_READ = 4
BLIND_VISION_RESERVATION_USD = Decimal("0.012")

_USCC_RE = re.compile(r"\b[0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10}\b")
_BLANK_TABLE_CLAIM_RE = re.compile(
    r"(?:(?:表\s*\d+|索引表|附录|情况表|汇总表|一览表|明细表|清单|表格|简历表)[^。；;\n]{0,14}(?:未填(?:报|写)?|空白|空缺|为空|未见填报|未见内容))"
    r"|(?:未填报内容|表内为空|空白表|未见该表|该标题下未见)"
)
_OCR_CONFLICT_CUE_RE = re.compile(
    r"毕业(?:学校|院校|证书)|校名|企业名称|单位名称|专业.*不一致|从事专业|名称.*不一致|名称.*差一字|识别为|手写签名|乙方姓名"
)
_LOW_RES_IMAGE_RE = re.compile(r"低分辨率|分辨率偏低|像素偏小|字迹可能模糊|不清晰")
_MISSING_CREDIT_SITE_RE = re.compile(
    r"(?:未检出|缺少|未见|未提供)[^。；;\n]{0,16}(?:信用|信誉|失信|裁判文书|政府采购)[^。；;\n]{0,16}(?:截图|查询|记录)"
)
_BLIND_STRIP_RE = re.compile(r"[“\"「『][^”\"」』]{1,40}[”\"」』]|是否(?:一致|为|是)|还是|不一致|矛盾|冲突|原图究竟")


# ---------------------------------------------------------------------------
# Strict Pydantic Schemas (Shared by Specialists & Split-Track Arbiters)
# ---------------------------------------------------------------------------

# Backward-compatible alias: AuditEvidenceRequest supports all 11 Codex harness actions
# (including legacy 6 actions + search_bid, read_image_ocr, inspect_tender_page_vision, eval_math, table_compute).
AuditEvidenceRequest = AuditToolRequest


class BusinessFindingVerdict(BaseModel):
    """Absolute-polarity verdict for one Round-1 business/local finding ID."""

    model_config = ConfigDict(extra="ignore")

    finding_id: str = Field(..., max_length=32)
    status: Literal[
        "confirmed_defect",
        "downgraded_info",
        "false_positive_dismissed",
        "merged_duplicate",
        "passed_check_dropped",
    ]
    merged_into_id: str = Field(default="", max_length=32)
    final_severity: Literal["blocker", "warning", "info", "none"] = "warning"
    refined_title: str = Field(default="", max_length=160)
    refined_location: str = Field(default="", max_length=200)
    refined_detail: str = Field(default="", max_length=1000)
    refined_suggestion: str = Field(default="", max_length=320)
    rationale: str = Field(default="", max_length=360)


class ArbiterNewFinding(BaseModel):
    """A brand-new verified defect uncovered directly by 1-hop fetched evidence."""

    model_config = ConfigDict(extra="ignore")

    check_id: Literal[
        "ai_body_semantics",
        "proof_qual_and_credit",
        "proof_personnel_consistency",
        "proof_performance_suitability",
    ] = "ai_body_semantics"
    severity: Literal["blocker", "warning", "info"] = "warning"
    title: str = Field(..., max_length=160)
    location: str = Field(..., max_length=200)
    detail: str = Field(..., max_length=1000)
    snippet: str = Field(default="", max_length=240)
    suggestion: str = Field(default="", max_length=320)


class BusinessArbiterOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    verdicts: list[BusinessFindingVerdict] = Field(default_factory=list, max_length=80)
    new_findings: list[ArbiterNewFinding] = Field(default_factory=list, max_length=15)
    summary_note: str = Field(default="", max_length=300)


class PricingFindingVerdict(BaseModel):
    """Absolute-polarity verdict for one local deterministic or Round-1 pricing finding ID."""

    model_config = ConfigDict(extra="ignore")

    finding_id: str = Field(..., max_length=32)
    status: Literal[
        "confirmed_defect",
        "downgraded_info",
        "false_positive_dismissed",
        "merged_duplicate",
        "passed_check_dropped",
    ]
    merged_into_id: str = Field(default="", max_length=32)
    final_severity: Literal["blocker", "warning", "info", "none"] = "warning"
    refined_title: str = Field(default="", max_length=160)
    refined_location: str = Field(default="", max_length=200)
    refined_detail: str = Field(default="", max_length=1000)
    refined_suggestion: str = Field(default="", max_length=320)
    rationale: str = Field(default="", max_length=360)


class PricingArbiterNewFinding(BaseModel):
    model_config = ConfigDict(extra="ignore")

    severity: Literal["blocker", "warning", "info"] = "warning"
    dimension: Literal[
        "tax_and_required_components",
        "boq_completeness_and_alignment",
        "cross_table_and_basis_consistency",
        "uppercase_and_unit_accuracy",
        "abnormal_or_template_risk",
    ] = "boq_completeness_and_alignment"
    title: str = Field(..., max_length=160)
    location: str = Field(..., max_length=200)
    detail: str = Field(..., max_length=1000)
    snippet: str = Field(default="", max_length=240)
    suggestion: str = Field(default="", max_length=320)


class PricingArbiterOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    local_verdicts: list[PricingFindingVerdict] = Field(default_factory=list, max_length=40)
    llm_verdicts: list[PricingFindingVerdict] = Field(default_factory=list, max_length=40)
    new_findings: list[PricingArbiterNewFinding] = Field(default_factory=list, max_length=15)
    summary_note: str = Field(default="", max_length=300)


# ---------------------------------------------------------------------------
# Pillar 1: Unified Single-Pass DocumentManifest & Dual-Track Evidence Corpus
# ---------------------------------------------------------------------------

def _clean_line(text: str, limit: int = 200) -> str:
    s = re.sub(r"\s+", " ", _norm(text or "")).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _xml_clean_table_rows_from_view(tbl: Any) -> list[list[str]]:
    """Extract clean logical rows from `TableView` using XML merged_ranges (`_iter_unique_row_cells`).

    NEVER drops distinct adjacent cells with identical text (e.g. `12 | 12 | 24`).
    """
    rows = getattr(tbl, "rows", None) or []
    cleaned: list[list[str]] = []
    for r_i, row in enumerate(rows, 1):
        vals = [
            re.sub(r"\s+", " ", _norm(str(cell or ""))).strip()
            for _c_i, cell in _iter_unique_row_cells(tbl, row, r_i)
        ]
        if any(vals):
            cleaned.append(vals)
    return cleaned


def _classify_table_owner(
    tbl: Any,
    specialist_tables: dict[str, set[int]] | None = None,
) -> str:
    idx = int(getattr(tbl, "index", 0) or 0)
    st = specialist_tables or {}
    if idx in (st.get("pricing") or ()):
        return "pricing"
    if idx in (st.get("personnel") or ()):
        return "personnel"
    if idx in (st.get("performance") or ()):
        return "performance"
    ch = _norm(str(getattr(tbl, "chapter", "") or ""))
    prec = _norm(str(getattr(tbl, "preceding_text", "") or ""))
    rows = getattr(tbl, "rows", None) or []
    if _is_non_pricing_form_table(ch, rows, prec):
        return "commercial"
    if any(k in ch for k in ("施工组织", "技术方案", "HSE", "质量管理", "进度计划", "工程概况", "资源投入")):
        return "technical"
    return "commercial"


def _load_tender_documents(
    tender_criteria: dict[str, Any] | None,
    store: LocalStore | None,
) -> tuple[dict[str, list[str]], list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Load searchable page-indexed tender documents from stored files or fall back to criteria excerpts.

    Respects `file_roles` in `tender_criteria`: files classified as `non_tender_internal` or
    `suspected_unrelated` are excluded from active tender indexing and recorded in `excluded_files`.
    """
    criteria = tender_criteria if isinstance(tender_criteria, dict) else {}
    tender_docs: dict[str, list[str]] = {}
    doc_metas: list[dict[str, Any]] = []
    file_refs: dict[str, dict[str, Any]] = {}
    excluded_files: list[dict[str, Any]] = []

    role_by_name: dict[str, dict[str, str]] = {}
    for item in (criteria.get("file_roles") or ()):
        if isinstance(item, dict):
            fn = str(item.get("filename") or "").strip()
            rl = str(item.get("role") or "").strip()
            if fn and rl:
                role_by_name[fn] = {"role": rl, "reason": str(item.get("reason") or "").strip()}

    tfiles = criteria.get("tender_files") if isinstance(criteria.get("tender_files"), list) else []
    if tfiles:
        from .bid_proof_auditor import _extract_docx_natural_order_text, _read_xlsx_bytes_text

        for idx, tf in enumerate(tfiles, 1):
            if not isinstance(tf, dict):
                continue
            skey = str(tf.get("storage_key") or "").strip()
            fname = str(tf.get("filename") or f"tender_{idx}").strip()
            fmt = str(tf.get("format") or "").lower().strip()
            role_info = role_by_name.get(fname)
            if role_info and role_info["role"] in {"non_tender_internal", "suspected_unrelated"}:
                excluded_files.append({
                    "filename": fname[:120],
                    "role": role_info["role"],
                    "reason": role_info["reason"][:200],
                })
                continue
            has_semantic_main = any(v["role"] == "tender_main" for v in role_by_name.values())
            if has_semantic_main:
                semantic_role = (role_info or {}).get("role") or "tender_supplement"
                role = "main" if semantic_role == "tender_main" else "attachment"
            else:
                role = "main" if tf.get("role") == "main" else "attachment"
                semantic_role = (role_info or {}).get("role") or ("tender_main" if role == "main" else "tender_supplement")
            doc_id = f"tender_{idx}"
            blob: bytes | None = None
            raw_in_mem = tf.get("_raw_bytes")
            if isinstance(raw_in_mem, (bytes, bytearray)):
                blob = bytes(raw_in_mem)
            elif store is not None and skey:
                try:
                    path = store.resolve(skey)
                    if path.is_file():
                        blob = path.read_bytes()
                except Exception:
                    blob = None
            if not blob:
                continue

            is_pdf = (fmt == "pdf" or blob[:5] == b"%PDF-")
            pages: list[str] = []
            try:
                if is_pdf:
                    reader = PdfReader(BytesIO(blob))
                    pages = [(_norm(pg.extract_text() or "")).strip() for pg in reader.pages]
                elif fmt in {"xlsx", "xlsm"}:
                    txt, _n = _read_xlsx_bytes_text(blob)
                    if txt.strip():
                        pages = [txt[i : i + 3000] for i in range(0, len(txt), 3000)]
                elif fmt == "docx":
                    txt = _extract_docx_natural_order_text(blob)
                    if txt.strip():
                        pages = [txt[i : i + 3000] for i in range(0, len(txt), 3000)]
                elif fmt == "txt":
                    txt = blob.decode("utf-8", errors="replace").strip()
                    if txt:
                        pages = [txt[i : i + 3000] for i in range(0, len(txt), 3000)]
            except Exception as exc:
                logger.debug("AuditEvidenceCorpus skipped unreadable tender file %s: %s", fname, type(exc).__name__)
                pages = []

            text_pages = sum(1 for p in pages if len(p) >= 20)
            tender_docs[doc_id] = pages
            file_refs[doc_id] = {
                "doc_id": doc_id,
                "storage_key": skey,
                "filename": fname[:120],
                "format": "pdf" if is_pdf else fmt,
                "pages": len(pages),
                **({"_raw_bytes": blob} if (is_pdf and not skey) else {}),
            }
            doc_metas.append({
                "doc_id": doc_id,
                "filename": fname[:120],
                "role": role,
                "semantic_role": semantic_role,
                "pages": len(pages),
                "text_pages": text_pages,
                "searchable": text_pages > 0,
                "can_inspect_vision": is_pdf and len(pages) > 0,
            })

    # Fallback: if no stored files yielded text (unit tests / quick-unpack precomputed criteria),
    # index `source_texts` or `reference_digest` + excerpts as a virtual `tender_digest` doc.
    if not any(any(len(p) >= 20 for p in pgs) for pgs in tender_docs.values()):
        fallback_chunks: list[str] = []
        src_texts = criteria.get("source_texts")
        if isinstance(src_texts, list):
            for st in src_texts:
                if isinstance(st, dict) and str(st.get("text") or "").strip():
                    fname = str(st.get("filename") or "招标文件")
                    if (role_by_name.get(fname) or {}).get("role") in {"non_tender_internal", "suspected_unrelated"}:
                        continue
                    txt = _norm(str(st.get("text") or "")).strip()
                    for i in range(0, len(txt), 3000):
                        fallback_chunks.append(f"[{fname}]\n{txt[i : i + 3000]}")
        if not fallback_chunks and isinstance(criteria.get("_per_file_texts"), (list, tuple)):
            for row in criteria.get("_per_file_texts") or ():
                if isinstance(row, (list, tuple)) and len(row) == 3 and isinstance(row[2], str) and row[2].strip():
                    fname = str(row[0] or "招标文件")
                    if (role_by_name.get(fname) or {}).get("role") in {"non_tender_internal", "suspected_unrelated"}:
                        continue
                    txt = _norm(row[2]).strip()
                    for i in range(0, len(txt), 3000):
                        fallback_chunks.append(f"[{fname}]\n{txt[i : i + 3000]}")
        if not fallback_chunks:
            parts: list[str] = []
            for key in ("reference_digest",):
                if criteria.get(key):
                    parts.append(str(criteria[key]))
            for key in ("disqualification_excerpts", "scoring_excerpts"):
                vals = criteria.get(key) or []
                if vals:
                    parts.append("\n".join(str(v) for v in vals))
            perf_ex = (criteria.get("performance_requirements") or {}).get("excerpts") or []
            if perf_ex:
                parts.append("\n".join(str(v) for v in perf_ex))
            joined = "\n\n".join(p for p in parts if p.strip())
            if joined:
                fallback_chunks = [joined[i : i + 3000] for i in range(0, len(joined), 3000)]
        if fallback_chunks:
            tender_docs["tender_digest"] = fallback_chunks
            doc_metas.append({
                "doc_id": "tender_digest",
                "filename": "招标摘要与关键条款",
                "role": "main",
                "semantic_role": "tender_main",
                "pages": len(fallback_chunks),
                "text_pages": len(fallback_chunks),
                "searchable": True,
                "can_inspect_vision": False,
            })

    return tender_docs, doc_metas, file_refs, excluded_files


def _extract_tender_toc_headings(tender_docs: dict[str, list[str]], limit: int = 35) -> list[dict[str, Any]]:
    headings: list[dict[str, Any]] = []
    heading_prefixes = (
        "否决响应", "废标", "第一章", "第二章", "第三章", "第四章", "第五章", "第六章", "第七章",
        "一、", "二、", "三、", "四、", "五、", "2.1", "2.2", "2.3", "2.4", "2.5", "2.6", "2.7",
    )
    for doc_id, pages in tender_docs.items():
        for pno, ptxt in enumerate(pages, 1):
            if not ptxt:
                continue
            for line in ptxt.splitlines():
                s = line.strip()
                if 3 <= len(s) <= 55 and any(s.startswith(p) for p in heading_prefixes):
                    headings.append({"doc_id": doc_id, "page": pno, "heading": s})
                    if len(headings) >= limit:
                        return headings
    return headings


@dataclass
class AuditEvidenceCorpus:
    """Single-pass unified index over the bid (DOCX or PDF) and real tender files."""

    view: Any
    source_format: str
    sections: list[dict[str, Any]]
    section_texts: dict[str, str]
    tables: dict[int, dict[str, Any]]
    images: list[dict[str, Any]]
    images_by_key: dict[str, dict[str, Any]]
    image_bytes_by_key: dict[str, bytes]
    tender_docs: dict[str, list[str]]
    tender_doc_metas: list[dict[str, Any]]
    tender_toc: list[dict[str, Any]]
    tender_file_refs: dict[str, dict[str, Any]] = field(default_factory=dict)
    excluded_tender_files: list[dict[str, Any]] = field(default_factory=list)
    primary_ocr_engine: str = ""
    bidder_company_name: str = ""
    identity_terms: dict[str, list[str]] = field(default_factory=dict)
    anonymizer: Callable[[str], str] | None = None

    def _transform_text(self, text: str, mode: Literal["business", "pricing"]) -> str:
        if mode == "business":
            safe, _ = redact_bid_pricing_text(text)
            return safe
        if self.anonymizer is not None:
            return self.anonymizer(text)
        return text

    def manifest_for(self, mode: Literal["business", "pricing"]) -> dict[str, Any]:
        """Build compact, track-safe DocumentManifest + TenderManifest for Round-1 specialists.

        Keeps total manifest size bounded (~10K-18K chars) even on 280+ chapter / 500-image mega-bids
        by summarizing bulk proof images by chapter & kind while preserving `search_bid` / `read_image_ocr`.
        """
        is_pdf_doc = self.source_format == "pdf"
        sec_list = [
            {
                "section_id": s["section_id"],
                "chapter": _clean_line(self._transform_text(s["chapter"], mode), 48),
                "chars": s["char_count"],
                "table_ids": s["table_ids"][:8],
                "image_count": s["image_count"],
                **(
                    {"pages": f"{s['page_start']}-{s['page_end']}"}
                    if (is_pdf_doc and s.get("page_start"))
                    else ({"est_pages": f"约第{s['page_start']}-{s['page_end']}页"} if s.get("page_start") else {})
                ),
            }
            for s in self.sections
        ]
        tbl_list = []
        for tid in sorted(self.tables):
            t = self.tables[tid]
            # Pricing track sees ALL non-personnel/non-performance tables (anonymized headers/chapters)
            # so weirdly named pricing/cost/BOQ tables are discoverable even if regex missed them!
            if mode == "pricing" and t["owner_module"] in {"personnel", "performance"}:
                continue
            tbl_list.append({
                "table_id": tid,
                "chapter": _clean_line(self._transform_text(t["chapter"], mode), 40),
                "owner": t["owner_module"],
                "total_rows": t["total_rows"],
                "non_empty_rows": t["non_empty_rows"],
                "header": _clean_line(self._transform_text(t["header_preview"], mode), 48),
                **(
                    {"page": t["page"]}
                    if (is_pdf_doc and t.get("page"))
                    else ({"est_page": f"约第{t['page']}页"} if t.get("page") else {})
                ),
            })
        img_fields: dict[str, Any] = {}
        if mode == "business":
            img_fields["proof_images_count"] = len(self.images)
            if len(self.images) <= 60:
                img_fields["proof_images_index"] = [
                    {
                        "image_id": im["candidate_id"],
                        "order": im["order_index"],
                        "chapter": _clean_line(self._transform_text(im["chapter"], mode), 36),
                        "location": _clean_line(self._transform_text(im["location"], mode), 48),
                        "doc_kind": im["doc_kind"],
                        "px": im["image_px"],
                        "has_image_bytes": im["candidate_id"] in self.image_bytes_by_key,
                    }
                    for im in self.images
                ]
            else:
                # For large bids (>60 images), group by chapter so manifest stays compact (~3K vs 24K chars)
                # while specialists can still search_bid(scope="ocr") or read_image_ocr(image_id) on demand.
                grouped: dict[str, dict[str, Any]] = {}
                for im in self.images:
                    ch = _clean_line(self._transform_text(im["chapter"], mode), 36) or "未分章"
                    rec = grouped.get(ch)
                    if rec is None:
                        rec = {
                            "chapter": ch,
                            "count": 0,
                            "first_id": im["candidate_id"],
                            "last_id": im["candidate_id"],
                            "kinds": [],
                        }
                        grouped[ch] = rec
                    rec["count"] += 1
                    rec["last_id"] = im["candidate_id"]
                    dk = str(im.get("doc_kind") or "")
                    if dk and dk not in rec["kinds"] and len(rec["kinds"]) < 4:
                        rec["kinds"].append(dk)
                img_fields["proof_images_by_chapter"] = list(grouped.values())[:50]
                # Still expose up to 30 high-priority non-bulk images (credit / qualification) directly
                core_imgs = [
                    im for im in self.images
                    if str(im.get("doc_kind") or "") in {"credit", "license", "qualification", "bank", "audit_report", "commitment"}
                ][:30]
                if core_imgs:
                    img_fields["proof_images_index"] = [
                        {
                            "image_id": im["candidate_id"],
                            "order": im["order_index"],
                            "chapter": _clean_line(self._transform_text(im["chapter"], mode), 36),
                            "doc_kind": im["doc_kind"],
                            "has_image_bytes": im["candidate_id"] in self.image_bytes_by_key,
                        }
                        for im in core_imgs
                    ]
        tender_toc = [
            {
                "doc_id": h["doc_id"],
                "page": h["page"],
                "heading": _clean_line(self._transform_text(h["heading"], mode), 48),
            }
            for h in self.tender_toc
        ]
        max_secs = 80
        max_tbls = 80
        out: dict[str, Any] = {
            "source_format": self.source_format,
            "sections": sec_list[:max_secs],
            "tables": tbl_list[:max_tbls],
            **img_fields,
            "tender_documents": [
                {
                    **m,
                    "filename": self._transform_text(m["filename"], mode),
                }
                for m in self.tender_doc_metas
            ],
            "tender_toc": tender_toc,
        }
        if len(sec_list) > max_secs:
            out["sections_omitted"] = len(sec_list) - max_secs
        if len(tbl_list) > max_tbls:
            out["tables_omitted"] = len(tbl_list) - max_tbls
        return out

    def table_handoff_roadsigns(self, excluded_table_ids: set[int]) -> list[str]:
        """Generate explicit non-empty handoff notices so no specialist ever mistakes an excluded table for blank."""
        signs: list[str] = []
        for tid in sorted(excluded_table_ids):
            t = self.tables.get(tid)
            if t is None or t["non_empty_rows"] <= 0:
                continue
            owner_lbl = {
                "pricing": "独立匿名报价专窗",
                "personnel": "人员证书与社保专窗",
                "performance": "业绩合适性专窗",
            }.get(t["owner_module"], "对应专窗")
            hdr = _clean_line(self._transform_text(t["header_preview"], "business"), 48)
            ch = _clean_line(self._transform_text(t["chapter"], "business"), 36)
            signs.append(
                f"[表{tid}（{ch} / {hdr}）共 {t['non_empty_rows']} 行非空，已移交{owner_lbl}核验，并非空白]"
            )
        return signs

    def read_bid_section(
        self,
        target: str,
        *,
        mode: Literal["business", "pricing"],
        max_chars: int = 5000,
    ) -> dict[str, Any]:
        tgt = str(target or "").strip()
        sec_id = tgt if tgt in self.section_texts else None
        if sec_id is None:
            for s in self.sections:
                if tgt and (tgt == s["section_id"] or tgt in s["chapter"] or s["chapter"] in tgt):
                    sec_id = s["section_id"]
                    break
        if sec_id is None:
            return {"status": "not_found", "target": tgt, "error": f"未找到章节 {tgt}"}
        raw_txt = self.section_texts[sec_id]
        safe_txt = self._transform_text(raw_txt, mode)
        return {
            "status": "ok",
            "section_id": sec_id,
            "chapter": self._transform_text(
                next((s["chapter"] for s in self.sections if s["section_id"] == sec_id), ""), mode
            ),
            "text": safe_txt[:max_chars],
            "truncated": len(safe_txt) > max_chars,
        }

    def search_bid(
        self,
        query: str,
        *,
        mode: Literal["business", "pricing"],
        scope: Literal["all", "paragraphs", "tables", "ocr"] = "all",
        max_hits: int = 12,
    ) -> dict[str, Any]:
        """Full-text keyword search across bid paragraphs, XML-clean tables, and (business track) OCR."""
        q = str(query or "").strip()
        if not q:
            return {"status": "empty", "query": q, "hits": []}
        terms = [x.strip() for x in re.split(r"[\s,，、/|]+", q) if len(x.strip()) >= 2]
        if not terms:
            terms = [q]

        hits: list[dict[str, Any]] = []
        if scope in {"all", "paragraphs"}:
            for sec in self.sections:
                sid = sec["section_id"]
                raw = self.section_texts.get(sid) or ""
                if not raw:
                    continue
                score = sum(1 for kw in terms if kw in raw)
                if score > 0:
                    pos = min((raw.find(kw) for kw in terms if kw in raw), default=0)
                    snip = raw[max(0, pos - 100) : pos + 280]
                    hits.append({
                        "kind": "section",
                        "target": sid,
                        "chapter": self._transform_text(sec["chapter"], mode),
                        "matched_terms": score,
                        "snippet": _clean_line(self._transform_text(snip, mode), 300),
                    })

        if scope in {"all", "tables"}:
            for tid, tbl in self.tables.items():
                if mode == "pricing" and tbl["owner_module"] in {"personnel", "performance"}:
                    continue
                if mode == "business" and tbl["owner_module"] == "pricing":
                    hdr_blob = f"{tbl['chapter']} {tbl['header_preview']}"
                    score = sum(1 for kw in terms if kw in hdr_blob)
                    if score > 0:
                        hits.append({
                            "kind": "table_handoff_roadsign",
                            "target": f"表{tid}",
                            "chapter": self._transform_text(tbl["chapter"], mode),
                            "matched_terms": score,
                            "snippet": f"表{tid}属于报价/清单表（共 {tbl['non_empty_rows']} 行非空），已移交独立匿名报价专窗核验。",
                        })
                    continue
                # Search table rows
                for r_no, row in enumerate(tbl["rows"], 1):
                    row_txt = " | ".join(row)
                    score = sum(1 for kw in terms if kw in row_txt)
                    if score > 0:
                        hits.append({
                            "kind": "table_row",
                            "target": f"表{tid}",
                            "row_no": r_no,
                            "chapter": self._transform_text(tbl["chapter"], mode),
                            "matched_terms": score,
                            "snippet": _clean_line(self._transform_text(row_txt, mode), 280),
                        })
                        break  # At most 1 top matching row per table to keep hits diverse

        if scope in {"all", "ocr"} and mode == "business":
            for im in self.images:
                ocr_txt = im.get("redacted_text") or im.get("redacted_excerpt") or ""
                if not ocr_txt:
                    continue
                score = sum(1 for kw in terms if kw in ocr_txt)
                if score > 0:
                    pos = min((ocr_txt.find(kw) for kw in terms if kw in ocr_txt), default=0)
                    snip = ocr_txt[max(0, pos - 90) : pos + 240]
                    hits.append({
                        "kind": "image_ocr",
                        "target": im["candidate_id"],
                        "order": im["order_index"],
                        "chapter": self._transform_text(im["chapter"], "business"),
                        "location": self._transform_text(im["location"], "business"),
                        "matched_terms": score,
                        "snippet": _clean_line(self._transform_text(snip, "business"), 280),
                    })

        hits.sort(key=lambda x: (-x["matched_terms"], x["kind"], str(x["target"])))
        return {
            "status": "ok",
            "query": q,
            "scope": scope,
            "total_hits": len(hits),
            "hits": hits[:max_hits],
        }

    def read_bid_table(
        self,
        target: str | int,
        *,
        mode: Literal["business", "pricing"],
        row_start: int | None = None,
        row_end: int | None = None,
        max_rows: int = 60,
    ) -> dict[str, Any]:
        m = re.search(r"\d+", str(target or ""))
        if not m:
            return {"status": "not_found", "target": str(target), "error": "缺少有效表号"}
        tid = int(m.group(0))
        t = self.tables.get(tid)
        if t is None:
            return {"status": "not_found", "table_id": tid, "error": f"未找到表 {tid}"}
        # Hard dual-track fence: business track NEVER receives raw pricing table amounts!
        if mode == "business" and t["owner_module"] == "pricing":
            return {
                "status": "handoff_roadsign",
                "table_id": tid,
                "chapter": self._transform_text(t["chapter"], "business"),
                "total_rows": t["total_rows"],
                "non_empty_rows": t["non_empty_rows"],
                "header": self._transform_text(t["header_preview"], "business"),
                "note": f"表{tid}属于报价/工程量清单表（共 {t['non_empty_rows']} 行非空），已移交独立匿名报价专窗核验，并非空白；商务窗禁止查看具体报价金额。",
            }
        # On pricing track, refuse non-pricing personnel/performance identity tables
        if mode == "pricing" and t["owner_module"] in {"personnel", "performance"}:
            return {
                "status": "blocked_by_privacy_fence",
                "table_id": tid,
                "note": "该表属于人员/业绩实名表，匿名报价专窗禁止调阅实名身份内容。",
            }
        all_rows = t["rows"]
        n_rows = len(all_rows)
        s = max(1, int(row_start)) if row_start is not None else 1
        cap_end = min(n_rows, s + max_rows - 1)
        e = min(cap_end, int(row_end)) if row_end is not None else cap_end
        if s > n_rows or s > e:
            rows_slice: list[list[str]] = []
            e = min(n_rows, max(s - 1, 0))
        else:
            rows_slice = all_rows[s - 1 : e]
        rows_out = [
            [self._transform_text(c, mode) for c in row]
            for row in rows_slice
        ]
        return {
            "status": "ok",
            "table_id": tid,
            "chapter": self._transform_text(t["chapter"], mode),
            "owner": t["owner_module"],
            "total_rows": t["total_rows"],
            "non_empty_rows": n_rows,
            "row_start": s,
            "row_end": e,
            "rows_shown": len(rows_out),
            "has_more": e < n_rows,
            "rows": rows_out,
        }

    def read_image_ocr(self, target: str, *, max_chars: int = 6000) -> dict[str, Any]:
        """Return full primary OCR text for one bid proof image (business track only)."""
        im, _raw = self.resolve_image_record(target)
        if im is None:
            return {"status": "not_found", "target": str(target), "error": f"未找到附图 {target}"}
        full_txt = self._transform_text(im.get("redacted_text") or im.get("redacted_excerpt") or "", "business")
        return {
            "status": "ok",
            "image_id": im["candidate_id"],
            "order": im["order_index"],
            "chapter": self._transform_text(im["chapter"], "business"),
            "location": self._transform_text(im["location"], "business"),
            "doc_kind": im["doc_kind"],
            "px": im["image_px"],
            "page_no": im.get("page_no"),
            "text": full_txt[:max_chars],
            "truncated": len(full_txt) > max_chars,
        }

    def table_compute(
        self,
        target: str | int,
        *,
        mode: Literal["business", "pricing"],
        col: int | str,
        op: Literal["sum", "count", "distinct", "duplicates"],
        row_start: int | None = None,
        row_end: int | None = None,
    ) -> dict[str, Any]:
        """Run exact Decimal column sum/count/distinct/duplicates on XML-clean rows with dual-track privacy."""
        m = re.search(r"\d+", str(target or ""))
        if not m:
            return {"status": "not_found", "target": str(target), "error": "缺少有效表号"}
        tid = int(m.group(0))
        t = self.tables.get(tid)
        if t is None:
            return {"status": "not_found", "table_id": tid, "error": f"未找到表 {tid}"}
        if mode == "business" and t["owner_module"] == "pricing":
            return {
                "status": "handoff_roadsign",
                "table_id": tid,
                "note": f"表{tid}属于报价/清单表，商务窗禁止统计其金额列，已交独立匿名报价专窗核算。",
            }
        if mode == "pricing" and t["owner_module"] in {"personnel", "performance"}:
            return {
                "status": "blocked_by_privacy_fence",
                "table_id": tid,
                "note": "该表属于人员/业绩实名表，匿名报价专窗禁止计算实名表。",
            }
        safe_rows = [
            [self._transform_text(c, mode) for c in row]
            for row in t["rows"]
        ]
        res = compute_table_op(safe_rows, col=col, op=op, row_start=row_start, row_end=row_end)
        res["table_id"] = tid
        res["chapter"] = self._transform_text(t["chapter"], mode)
        return res

    def render_tender_page_bytes(
        self,
        doc_id: str,
        page_no: int,
        *,
        store: LocalStore | None = None,
        scale: float = 2.2,
    ) -> tuple[bytes | None, dict[str, Any]]:
        """Render 1-based `page_no` of a tender PDF file to JPEG bytes for on-demand visual inspection."""
        did = str(doc_id or "").strip()
        ref = self.tender_file_refs.get(did)
        if ref is None:
            # Allow matching by filename substring or fallback to first PDF ref
            for candidate_ref in self.tender_file_refs.values():
                if did and did in str(candidate_ref.get("filename") or ""):
                    ref = candidate_ref
                    break
            if ref is None and not did:
                ref = next((r for r in self.tender_file_refs.values() if r.get("format") == "pdf"), None)
        if ref is None:
            return None, {"error": f"未找到招标 PDF 文件 {doc_id or '(空)'}"}
        if ref.get("format") != "pdf":
            return None, {"error": f"文件 {ref.get('filename')} 非 PDF 格式，请用 read_tender_pages 读取文本"}

        pdf_bytes: bytes | None = ref.get("_raw_bytes")
        if not pdf_bytes and store is not None and ref.get("storage_key"):
            try:
                p = store.resolve(str(ref["storage_key"]))
                if p.is_file():
                    pdf_bytes = p.read_bytes()
            except Exception as exc:
                return None, {"error": f"读取招标原件失败: {type(exc).__name__}"}
        if not pdf_bytes:
            return None, {"error": f"招标文件 {ref.get('filename')} 原件字节不可用"}

        try:
            img_bytes, px = render_pdf_page_bytes(pdf_bytes, int(page_no), scale=scale)
            return img_bytes, {
                "doc_id": ref["doc_id"],
                "filename": ref["filename"],
                "page_no": int(page_no),
                "px": px,
            }
        except Exception as exc:
            return None, {"error": str(exc)[:180]}

    def search_tender(
        self,
        query: str,
        *,
        mode: Literal["business", "pricing"],
        doc_id: str = "",
        max_hits: int = 5,
        auto_attach_pages: int = 2,
    ) -> dict[str, Any]:
        q = str(query or "").strip()
        if not q or not self.tender_docs:
            return {"status": "empty", "query": q, "hits": [], "pages": []}
        terms = [x.strip() for x in re.split(r"[\s,，、/|]+", q) if len(x.strip()) >= 2]
        if not terms:
            terms = [q]
        target_docs = [doc_id] if (doc_id and doc_id in self.tender_docs) else list(self.tender_docs.keys())
        hits: list[dict[str, Any]] = []
        for did in target_docs:
            for pno, ptxt in enumerate(self.tender_docs[did], 1):
                if not ptxt:
                    continue
                score = sum(1 for kw in terms if kw in ptxt)
                if score > 0:
                    first_pos = min((ptxt.find(kw) for kw in terms if kw in ptxt), default=0)
                    snip = ptxt[max(0, first_pos - 120) : first_pos + 360]
                    hits.append({
                        "doc_id": did,
                        "page": pno,
                        "matched_terms": score,
                        "snippet": _clean_line(self._transform_text(snip, mode), 360),
                    })
        hits.sort(key=lambda x: (-x["matched_terms"], x["doc_id"], x["page"]))
        top_hits = hits[:max_hits]
        # Auto-attach top matching page + next page so footnotes on page+1 (e.g. "注：由评审小组查询") are never missed!
        attached_pages: list[dict[str, Any]] = []
        seen_pages: set[tuple[str, int]] = set()
        for h in top_hits[:auto_attach_pages]:
            did = h["doc_id"]
            pno = h["page"]
            for p in (pno, pno + 1):
                if (did, p) in seen_pages or p > len(self.tender_docs[did]):
                    continue
                seen_pages.add((did, p))
                attached_pages.append({
                    "doc_id": did,
                    "page": p,
                    "text": self._transform_text(self.tender_docs[did][p - 1], mode)[:3200],
                })
        return {
            "status": "ok",
            "query": q,
            "total_hits": len(hits),
            "top_hits": top_hits,
            "pages": attached_pages,
        }

    def read_tender_pages(
        self,
        doc_id: str,
        start_page: int | None,
        end_page: int | None,
        *,
        mode: Literal["business", "pricing"],
    ) -> dict[str, Any]:
        did = doc_id if doc_id in self.tender_docs else (next(iter(self.tender_docs), ""))
        if not did or did not in self.tender_docs:
            return {"status": "not_found", "error": "未找到可检索招标文件"}
        pages = self.tender_docs[did]
        s = max(1, int(start_page or 1))
        e = min(len(pages), max(s, int(end_page or s)), s + MAX_TENDER_PAGES_PER_READ - 1)
        out = [
            {
                "page": pno,
                "text": self._transform_text(pages[pno - 1], mode)[:3500],
            }
            for pno in range(s, e + 1)
        ]
        return {"status": "ok", "doc_id": did, "pages": out}

    @staticmethod
    def _extract_explicit_image_order(key: str) -> int | None:
        m = re.search(r"img_0*(\d+)|第\s*(\d+)\s*张(?:附图|扫描件|原图|图)?", key, re.IGNORECASE)
        if m:
            return int(m.group(1) or m.group(2))
        if re.fullmatch(r"\d+", key):
            return int(key)
        return None

    def read_adjacent_images(self, target: str, radius: int = 3) -> dict[str, Any]:
        key = str(target or "").strip()
        r = max(1, min(int(radius or 3), 5))
        idx = None
        for i, im in enumerate(self.images):
            if key in {im["candidate_id"], str(im["order_index"]), f"img_{im['order_index']:03d}"}:
                idx = i
                break
        if idx is None:
            oi = self._extract_explicit_image_order(key)
            if oi is None:
                m = re.search(r"(\d+)", key)
                oi = int(m.group(1)) if m else None
            if oi is not None:
                idx = next((i for i, im in enumerate(self.images) if im["order_index"] == oi), None)
        if idx is None:
            return {"status": "not_found", "target": key, "error": f"未找到附图 {key}"}
        lo = max(0, idx - r)
        hi = min(len(self.images), idx + r + 1)
        neighbors = [
            {
                "image_id": im["candidate_id"],
                "order": im["order_index"],
                "chapter": self._transform_text(im["chapter"], "business"),
                "location": self._transform_text(im["location"], "business"),
                "doc_kind": im["doc_kind"],
                "px": im["image_px"],
                "excerpt": self._transform_text(im["redacted_excerpt"], "business")[:200],
                "is_target": (i == idx),
            }
            for i, im in enumerate(self.images[lo:hi], lo)
        ]
        return {"status": "ok", "target": self.images[idx]["candidate_id"], "neighbors": neighbors}

    def resolve_image_record(self, target: str) -> tuple[dict[str, Any] | None, bytes | None]:
        key = str(target or "").strip()
        if not key:
            return None, None
        im = self.images_by_key.get(key)
        if im is None:
            oi = self._extract_explicit_image_order(key)
            if oi is None:
                m = re.search(r"(\d+)", key)
                oi = int(m.group(1)) if m else None
            if oi is not None:
                im = next((x for x in self.images if x["order_index"] == oi), None)
        if im is None:
            return None, None
        raw = self.image_bytes_by_key.get(im["candidate_id"])
        return im, raw


def build_audit_evidence_corpus(
    *,
    view: Any,
    source_format: str,
    ocr_pages: list[dict[str, Any]] | None = None,
    proof_image_bytes: dict[str, bytes] | None = None,
    tender_criteria: dict[str, Any] | None = None,
    store: LocalStore | None = None,
    specialist_tables: dict[str, set[int]] | None = None,
    primary_ocr_engine: str = "",
    bidder_company_name: str = "",
    identity_terms: dict[str, list[str]] | None = None,
    anonymizer: Callable[[str], str] | None = None,
) -> AuditEvidenceCorpus:
    """Build a single-pass AuditEvidenceCorpus unifying bid sections, XML-clean tables, proof images, and tender PDFs."""
    # 1. Sections (single pass over DocumentView.paragraphs, keeping chapter order & PDF page bounds)
    sections: list[dict[str, Any]] = []
    section_texts: dict[str, str] = {}
    ch_to_idx: dict[str, int] = {}
    sec_lines: list[list[str]] = []

    def _ensure_sec(ch_name: str) -> int:
        ch = (ch_name or "封面/前置").strip() or "封面/前置"
        if ch not in ch_to_idx:
            ch_to_idx[ch] = len(sections)
            sections.append({
                "section_id": f"S{len(sections) + 1:02d}",
                "chapter": ch,
                "char_count": 0,
                "para_count": 0,
                "page_start": None,
                "page_end": None,
                "table_ids": [],
                "image_count": 0,
            })
            sec_lines.append([])
        return ch_to_idx[ch]

    for p in getattr(view, "paragraphs", ()) or ():
        ch = getattr(p, "chapter", "") or "封面/前置"
        idx = _ensure_sec(ch)
        txt = _norm(getattr(p, "text", "") or "").strip()
        pg = getattr(p, "page", None)
        sec = sections[idx]
        if pg is not None:
            sec["page_start"] = pg if sec["page_start"] is None else min(sec["page_start"], pg)
            sec["page_end"] = pg if sec["page_end"] is None else max(sec["page_end"], pg)
        if txt:
            sec["para_count"] += 1
            sec["char_count"] += len(txt)
            if pg is not None:
                is_est = bool(getattr(p, "page_estimated", False)) or (source_format != "pdf")
                prefix = f"[约第{pg}页]" if is_est else f"[PDF第{pg}页]"
            else:
                prefix = f"[P{getattr(p, 'index', 0)}]"
            sec_lines[idx].append(f"{prefix} {txt}")

    # 2. Tables (single pass over DocumentView.tables with XML-clean `_iter_unique_row_cells`)
    tables: dict[int, dict[str, Any]] = {}
    for tbl in getattr(view, "tables", ()) or ():
        tid = int(getattr(tbl, "index", 0) or 0)
        if tid <= 0:
            continue
        ch = getattr(tbl, "chapter", "") or "封面/前置"
        sidx = _ensure_sec(ch)
        sections[sidx]["table_ids"].append(tid)
        clean_rows = _xml_clean_table_rows_from_view(tbl)
        hdr_preview = " | ".join((clean_rows[0] if clean_rows else [])[:8])[:120]
        owner = _classify_table_owner(tbl, specialist_tables)
        tables[tid] = {
            "table_id": tid,
            "chapter": ch,
            "page": getattr(tbl, "page", None),
            "owner_module": owner,
            "total_rows": len(getattr(tbl, "rows", None) or []),
            "non_empty_rows": len(clean_rows),
            "header_preview": hdr_preview,
            "rows": clean_rows,
        }

    for sec, lines in zip(sections, sec_lines):
        section_texts[sec["section_id"]] = f"【{sec['chapter']}】\n" + "\n".join(lines)

    # 3. Proof images (single source of truth from `ocr_pages`, already aligned with DocumentView!)
    images: list[dict[str, Any]] = []
    images_by_key: dict[str, dict[str, Any]] = {}
    raw_map: dict[str, bytes] = dict(proof_image_bytes or {})
    sorted_pages = sorted(
        list(ocr_pages or ()),
        key=lambda p: int(p.get("order_index") or 0),
    )
    for idx_i, p in enumerate(sorted_pages, 1):
        cid = str(p.get("candidate_id") or f"img_{idx_i:03d}")
        oi = int(p.get("order_index") or idx_i)
        ch = str(p.get("chapter") or "附件")
        if ch in ch_to_idx:
            sections[ch_to_idx[ch]]["image_count"] += 1
        rec = {
            "candidate_id": cid,
            "order_index": oi,
            "paragraph_index": p.get("paragraph_index"),
            "page_no": p.get("page_no"),
            "chapter": ch,
            "location": str(p.get("location") or ""),
            "image_px": list(p.get("image_px") or [0, 0]),
            "bucket": str(p.get("bucket") or ""),
            "doc_kind": str(p.get("doc_kind") or ""),
            "image_sha256": str(p.get("image_sha256") or ""),
            "redacted_excerpt": str(p.get("redacted_excerpt") or ""),
            "redacted_text": str(p.get("redacted_text") or ""),
        }
        images.append(rec)
        images_by_key[cid] = rec
        images_by_key[str(oi)] = rec
        if isinstance(p.get("_image_bytes"), (bytes, bytearray)):
            raw_map[cid] = bytes(p["_image_bytes"])

    # 4. Real tender files index (respects `file_roles` exclusion & preserves PDF refs for vision)
    tender_docs, tender_doc_metas, tender_file_refs, excluded_tender_files = _load_tender_documents(tender_criteria, store)
    tender_toc = _extract_tender_toc_headings(tender_docs)

    return AuditEvidenceCorpus(
        view=view,
        source_format=source_format,
        sections=sections,
        section_texts=section_texts,
        tables=tables,
        images=images,
        images_by_key=images_by_key,
        image_bytes_by_key=raw_map,
        tender_docs=tender_docs,
        tender_doc_metas=tender_doc_metas,
        tender_toc=tender_toc,
        tender_file_refs=tender_file_refs,
        excluded_tender_files=excluded_tender_files,
        primary_ocr_engine=primary_ocr_engine,
        bidder_company_name=bidder_company_name,
        identity_terms=dict(identity_terms or {}),
        anonymizer=anonymizer,
    )


# ---------------------------------------------------------------------------
# Pillar 2: Strictly Blind Heterogeneous Vision Verification
# ---------------------------------------------------------------------------

def sanitize_blind_fields(
    neutral_fields: list[str] | None,
    *,
    forbidden_tokens: list[str] | None = None,
) -> list[str]:
    """Mechanically enforce strict blindness: strip quotes, comparison prompts, and claimed bid values."""
    cleaned: list[str] = []
    for raw in neutral_fields or ():
        s = _norm(str(raw or "")).strip()
        s = _BLIND_STRIP_RE.sub("", s)
        for tok in forbidden_tokens or ():
            if len(tok) >= 2 and tok in s:
                s = s.replace(tok, "")
        s = re.sub(r"[\s:：,，;；?？!！()（）]+", "", s)[:24]
        if s and s not in cleaned:
            cleaned.append(s)
    if not cleaned:
        cleaned = ["证照/单据类型", "核心名称或专业", "编号与有效期", "印章文字", "图像清晰度"]
    return cleaned[:8]


class _PipelineStoreHolder:
    def __init__(self, store: LocalStore):
        self.store = store


def _compose_with_zoomed_center(img: Image.Image) -> Image.Image:
    """Stack full image (top) + 2x magnified central content crop (bottom) into ONE image.

    Single-image composite works identically on single-image OCR endpoints (e.g. DashScope qwen3.5-ocr)
    and multi-image vision models, giving crystal-clear glyphs for tiny-font desktop web screenshots
    and small-print scans while preserving full-page context (URL bar, footer timestamps, seals).
    """
    rgb = img.convert("RGB")
    w, h = rgb.size
    crop = rgb.crop((int(w * 0.10), int(h * 0.16), int(w * 0.90), int(h * 0.78)))
    cw, ch = crop.size
    target_w = min(2200, max(w, cw * 2))
    scale = target_w / float(max(1, cw))
    zoom = crop.resize((max(1, int(cw * scale)), max(1, int(ch * scale))), Image.Resampling.LANCZOS)
    zw, zh = zoom.size
    # Scale top full image to match width if narrower, keeping aspect ratio intact
    top_w, top_h = w, h
    if top_w < zw:
        t_scale = zw / float(max(1, top_w))
        top_img = rgb.resize((max(1, int(top_w * t_scale)), max(1, int(top_h * t_scale))), Image.Resampling.LANCZOS)
    else:
        top_img = rgb
    gap = 12
    canvas_w = max(top_img.size[0], zw)
    canvas_h = top_img.size[1] + gap + zh
    canvas = Image.new("RGB", (canvas_w, canvas_h), (235, 235, 235))
    canvas.paste(top_img, (0, 0))
    canvas.paste(zoom, (0, top_img.size[1] + gap))
    return canvas


def _encode_jpeg_data_url(img: Image.Image, *, max_edge: int = 2200, quality: int = 93) -> str:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if max(w, h) > max_edge:
        scale = max_edge / float(max(w, h))
        rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def blind_vision_recheck(
    img_bytes: bytes,
    neutral_fields: list[str],
    *,
    primary_ocr_engine: str = "",
    forbidden_tokens: list[str] | None = None,
    store: LocalStore | None = None,
    vision_caller: Callable[[str, bytes, list[str], str], dict[str, Any]] | None = None,
    rotate: float = 0.0,
    region: str = "full",
    crop_box: list[float] | None = None,
) -> dict[str, Any]:
    """Perform ONE strictly blind, heterogeneous visual re-check on an original scan image.

    Supports arbitrary-angle clockwise rotation (`rotate`: e.g. `90`, `180`, `20`, `30`, `-15`)
    and named region (`top`/`center`/`bottom`/`bottom_right`...) or normalized `0..1000` `crop_box`.
    Anti-echo-chamber routing:
    - If primary OCR was DeepSeek -> prefers DashScope `qwen3.5-ocr` (independent 2nd engine).
    - If primary OCR was DashScope or Intranet Paddle -> prefers DeepSeek `deepseek-flash` vision.
    - If only a single vision engine is configured -> attaches an automatic zoomed central crop
      alongside the full image (when viewing full frame) to break small-font misreads.
    Zero automatic retries; every call records exact engine, applied transform, latency, and RMB cost.
    """
    safe_fields = sanitize_blind_fields(neutral_fields, forbidden_tokens=forbidden_tokens)
    eff_bytes, transform_info = rotate_and_crop_image(
        img_bytes,
        rotate=rotate,
        region=region,
        crop_box=crop_box,
    )
    img_sha = sha256(eff_bytes).hexdigest()

    # Select heterogeneous engine
    prim = (primary_ocr_engine or "").strip().lower()
    ds_status = dashscope_ocr_status()
    dashscope_ok = bool(ds_status.get("ok"))
    deepseek_key = ""
    try:
        from .semi_finished_runner import _credential as _ds_cred
        deepseek_key = _ds_cred()
    except Exception:
        deepseek_key = ""

    use_zoom_crop = False
    if prim in {"deepseek", "deepseek_vision", ""}:
        if dashscope_ok:
            engine = "dashscope_qwen_ocr"
        elif deepseek_key:
            engine = "deepseek_vision_zoom"
            use_zoom_crop = True
        else:
            engine = "offline"
    else:
        if deepseek_key:
            engine = "deepseek_vision"
        elif dashscope_ok:
            engine = "dashscope_qwen_ocr_zoom"
            use_zoom_crop = True
        else:
            engine = "offline"

    if vision_caller is not None:
        eff_engine = engine if engine != "offline" else "injected_vision"
        out = dict(vision_caller(img_sha, eff_bytes, safe_fields, eff_engine))
        out.setdefault("engine", eff_engine)
        out.setdefault("requested_fields", safe_fields)
        out.setdefault("image_sha256", img_sha)
        out.setdefault("image_transform", transform_info)
        return out

    if engine == "offline":
        return {
            "status": "unavailable",
            "engine": "offline",
            "requested_fields": safe_fields,
            "image_sha256": img_sha,
            "image_transform": transform_info,
            "cost_cny": 0.0,
            "error": "未配置可用的独立视觉复核模型",
        }

    t0 = perf_counter()
    fields_str = "、".join(safe_fields)
    prompt = (
        "你是客观独立的文档原图转录员。请仅依据眼前这张原始图片，逐字原样转录以下要素，"
        "绝不脑补、猜字或纠正错别字，看到什么字就写什么字：\n"
        f"需逐字转录的要素：{fields_str}\n"
        "若某要素在正文中并无印刷体文字，仅见于被正文压盖或弯曲变形的圆形/椭圆印章中，或被红章压盖/字号极小无法100%清晰辨认，"
        "请在对应字段填“未见印刷体（仅见压字/弯曲印章或印章遮挡无法确切辨认）”并在 unclear_parts 说明，严禁猜测或拼凑其他公司名、年份或数字！\n"
        "请严格区分「编制单位/持证单位」与「审计机构/会计师事务所/签发机关」各自印章，严禁把审计机构或发证机关印章文字混读为编制单位。\n"
        "请同时客观评估图片方向与清晰度：若整页明显倒置或倾斜（含 90°/180°/270° 或 15°~45° 倾斜），请在 orientation_hint 说明建议顺时针旋转角度；"
        "字迹清楚可读标 clear，局部模糊标 partial，严重模糊无法辨认标 blurry。\n"
        '严格仅输出一个 JSON 对象：{"document_type":"图片证照/单据/截图类型",'
        '"extracted_fields":{"要素名":"逐字原样转录"},"seal_text":"印章内清晰可见文字（无则填无）",'
        '"legibility":"clear|partial|blurry","orientation_hint":"upright 或建议顺时针旋转角度如 rotate_cw:90 / rotate_cw:-25",'
        '"unclear_parts":"模糊处说明或空字符串","confidence":"high|medium|low"}'
    )

    is_dashscope = engine.startswith("dashscope")
    img_url_extra = {} if is_dashscope else {"detail": "high"}
    already_cropped = transform_info.get("applied_region") not in {None, "full"}
    with Image.open(BytesIO(eff_bytes)) as im:
        w, h = im.size
        is_landscape_dense = (not already_cropped) and w >= 1000 and (w / float(max(1, h))) >= 1.15
        is_wide_screenshot = (not already_cropped) and w >= 1000 and (w / float(max(1, h))) >= 1.45
        need_zoom = (not already_cropped) and (use_zoom_crop or is_wide_screenshot or is_landscape_dense)
        if need_zoom and is_dashscope:
            # Single-image vertical composite keeps 100% compatibility with single-image OCR APIs
            composite = _compose_with_zoomed_center(im)
            content_blocks: list[dict[str, Any]] = [
                {"type": "image_url", "image_url": {"url": _encode_jpeg_data_url(composite, max_edge=2600), **img_url_extra}}
            ]
            prompt += "\n（说明：图下半部分为原图中心正文/表格区的 2 倍高清放大特写，请优先依据下半部分放大区逐字辨认细小汉字，结合上半部分核对页面完整信息。）"
        else:
            content_blocks = [
                {"type": "image_url", "image_url": {"url": _encode_jpeg_data_url(im), **img_url_extra}}
            ]
            if need_zoom:
                if is_landscape_dense:
                    # Landscape dense tables (e.g. financial statements / wide certificates) keep title,
                    # entity name, and report date in the top header band (y=0.03..0.38): NEVER slice off top 16%!
                    crop = im.crop((int(w * 0.03), int(h * 0.03), int(w * 0.97), int(h * 0.38)))
                    content_blocks.append(
                        {"type": "image_url", "image_url": {"url": _encode_jpeg_data_url(crop, max_edge=2400), **img_url_extra}}
                    )
                    prompt += "\n（附第 2 张图为原图顶部抬头/编制单位/日期区高清放大特写，请优先依据该放大图逐字辨认表头单位名、报表日期与印章。）"
                else:
                    crop = im.crop((int(w * 0.06), int(h * 0.06), int(w * 0.94), int(h * 0.78)))
                    content_blocks.append(
                        {"type": "image_url", "image_url": {"url": _encode_jpeg_data_url(crop, max_edge=2200), **img_url_extra}}
                    )
                    prompt += "\n（附第 2 张图为原图核心文字区高清放大特写，请结合逐字辨认细笔画汉字与印章。）"
    content_blocks.append({"type": "text", "text": prompt})

    if is_dashscope:
        url = dashscope_ocr_endpoint()
        model = dashscope_ocr_model()
        secret = resolve_dashscope_api_key() or ""
        req_body: dict[str, Any] = {
            "model": model,
            "temperature": 0,
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": content_blocks}],
        }
    else:
        url = provider.DEEPSEEK_DIRECT_ENDPOINT
        model = provider.DEEPSEEK_DIRECT_MODEL
        secret = deepseek_key
        req_body = {
            "model": model,
            "temperature": 0,
            "max_tokens": 1024,
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": content_blocks}],
        }

    wire = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
    holder = _PipelineStoreHolder(store) if (store is not None and not is_dashscope) else None
    call_id = uuid4().hex
    started_at = datetime.now(timezone.utc)
    state = "transport_unknown"
    amount: Decimal | None = None
    evidence: dict[str, Any] = {
        "model": model,
        "operation": "standalone_blind_vision_recheck",
        "image_sha256": img_sha,
        "engine": engine,
    }
    if holder is not None:
        try:
            admit(holder, call_id, "standalone_blind_vision_recheck", BLIND_VISION_RESERVATION_USD, evidence)
        except ArchiveAssistantError as exc:
            return {
                "status": "budget_exceeded",
                "engine": engine,
                "requested_fields": safe_fields,
                "image_sha256": img_sha,
                "cost_cny": 0.0,
                "error": exc.message,
            }

    try:
        # `_default_transport` signature: (endpoint: str, api_key: str, payload_bytes: bytes, timeout: float)
        status_code, resp_bytes = _dashscope_default_transport(url, secret, wire, 75.0)
        if status_code < 200 or status_code >= 300:
            state = "http_error"
            return {
                "status": "failed",
                "engine": engine,
                "requested_fields": safe_fields,
                "image_sha256": img_sha,
                "cost_cny": 0.0,
                "error": f"HTTP {status_code}",
            }
        resp_obj = json.loads(resp_bytes.decode("utf-8", errors="replace"))
        usage = resp_obj.get("usage") if isinstance(resp_obj.get("usage"), dict) else {}
        if is_dashscope:
            p_tok = int(usage.get("prompt_tokens") or 0)
            c_tok = int(usage.get("completion_tokens") or 0)
            cost_cny = float(_estimate_dashscope_ocr_cny(p_tok, c_tok))
        else:
            amount = model_cost(usage)
            cny = deepseek_cost_cny(usage, model=model, at=started_at)
            cost_cny = float(cny["actual_cost_cny"]) if cny is not None else 0.0
        raw_content = str((((resp_obj.get("choices") or [{}])[0].get("message") or {}).get("content")) or "").strip()
        raw_content = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw_content, flags=re.IGNORECASE).strip()
        parsed_dict: dict[str, Any]
        try:
            obj = json.loads(raw_content)
            parsed_dict = obj if isinstance(obj, dict) else {"raw_transcription": raw_content}
        except Exception:
            # DashScope qwen3.5-ocr sometimes replies in clean plain text instead of strict JSON — preserve verbatim!
            parsed_dict = {
                "document_type": "",
                "raw_transcription": raw_content[:1200],
                "legibility": "clear" if len(raw_content) >= 12 else "partial",
                "confidence": "high" if len(raw_content) >= 12 else "medium",
            }
        state = "completed"
        return {
            "status": "ok",
            "engine": engine,
            "model": model,
            "requested_fields": safe_fields,
            "image_sha256": img_sha,
            "image_transform": transform_info,
            "duration_ms": int((perf_counter() - t0) * 1000),
            "cost_cny": round(cost_cny, 6),
            "result": parsed_dict,
        }
    except Exception as exc:
        state = "failed"
        logger.warning("Blind vision recheck (%s) failed: %s: %s", engine, type(exc).__name__, str(exc)[:180])
        return {
            "status": "failed",
            "engine": engine,
            "requested_fields": safe_fields,
            "image_sha256": img_sha,
            "cost_cny": 0.0,
            "error": type(exc).__name__,
        }
    finally:
        if holder is not None:
            finish(holder, call_id, state, amount, evidence)


# ---------------------------------------------------------------------------
# Pillar 3: Bounded 1-Hop Evidence Executor + Zero-Cost Programmatic Auto-Guards
# ---------------------------------------------------------------------------

def _entity_uscc_corroboration(corpus: AuditEvidenceCorpus) -> dict[str, Any]:
    """Find the bid's dominant 18-char USCC across business license / basic info to prevent single-char OCR false blockers."""
    counts: dict[str, int] = {}
    for tbl in corpus.tables.values():
        if tbl["owner_module"] == "pricing":
            continue
        blob = " ".join(" ".join(r) for r in tbl["rows"][:25])
        for m in _USCC_RE.finditer(blob):
            counts[m.group(0)] = counts.get(m.group(0), 0) + 1
    for im in corpus.images:
        if im["doc_kind"] in {"qualification", "credit"}:
            for m in _USCC_RE.finditer(im.get("redacted_text") or ""):
                counts[m.group(0)] = counts.get(m.group(0), 0) + 1
    if not counts:
        return {}
    dominant = max(counts.items(), key=lambda kv: kv[1])[0]
    matched_docs = [
        {"image_id": im["candidate_id"], "location": im["location"], "doc_kind": im["doc_kind"]}
        for im in corpus.images
        if dominant in (im.get("redacted_text") or "")
    ]
    return {"dominant_uscc": dominant, "matched_proof_count": len(matched_docs), "matched_proofs": matched_docs[:12]}


def execute_evidence_requests(
    corpus: AuditEvidenceCorpus,
    requests: list[AuditEvidenceRequest],
    *,
    mode: Literal["business", "pricing"],
    findings_for_auto_guards: list[dict[str, Any]] | None = None,
    forbidden_blind_tokens: list[str] | None = None,
    store: LocalStore | None = None,
    vision_caller: Callable[[str, bytes, list[str], str], dict[str, Any]] | None = None,
    max_requests: int | None = None,
    max_vision_calls: int = MAX_BLIND_VISION_RECHECKS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Execute bounded 1-hop evidence requests + zero-cost auto-guards for one privacy track."""
    t0 = perf_counter()
    req_cap = max_requests if max_requests is not None else (
        MAX_BUSINESS_EVIDENCE_REQUESTS if mode == "business" else MAX_PRICING_EVIDENCE_REQUESTS
    )
    dedup_keys: dict[tuple[str, str, str], AuditEvidenceRequest] = {}
    normalized_reqs: list[AuditEvidenceRequest] = []

    for rq in requests or ():
        if mode == "pricing" and rq.action in {"inspect_image_vision", "read_adjacent_images"}:
            continue  # Pricing track NEVER inspects raw proof images (may contain bidder identity!)
        eff_rq = rq
        if rq.action == "inspect_image_vision":
            im_rec, _ = corpus.resolve_image_record(rq.target)
            if im_rec is not None:
                eff_rq = rq.model_copy(update={"target": im_rec["candidate_id"]})
        dkey = (
            eff_rq.action,
            str(eff_rq.target or "").strip(),
            str(eff_rq.query or f"{eff_rq.doc_id}:{eff_rq.start_page}-{eff_rq.end_page}").strip(),
        )
        if dkey in dedup_keys:
            # Merge neutral_fields when two specialists independently request vision on the same physical image
            if eff_rq.action == "inspect_image_vision" and eff_rq.neutral_fields:
                prev = dedup_keys[dkey]
                merged_fields = list(dict.fromkeys([*prev.neutral_fields, *eff_rq.neutral_fields]))[:8]
                prev.neutral_fields = merged_fields
            continue
        dedup_keys[dkey] = eff_rq
        normalized_reqs.append(eff_rq)
        if len(normalized_reqs) >= req_cap:
            break

    # Zero-cost Auto-Guard 1 (Business Track): if any R1 finding explicitly claims a non-empty table is blank,
    # automatically fetch that table even if the specialist forgot to emit `read_bid_table`!
    auto_guards_triggered: list[str] = []
    if mode == "business" and findings_for_auto_guards:
        fetched_tids = {
            int(m.group(0))
            for rq in normalized_reqs
            if rq.action == "read_bid_table"
            for m in [re.search(r"\d+", rq.target)]
            if m
        }
        for f in findings_for_auto_guards:
            title_loc = f"{f.get('title') or ''} {f.get('location') or ''}"
            blob = f"{title_loc} {f.get('detail') or ''}"
            if not _BLANK_TABLE_CLAIM_RE.search(blob):
                continue
            for tid, tbl in corpus.tables.items():
                if tbl["non_empty_rows"] <= 1 or tid in fetched_tids:
                    continue
                ch = tbl["chapter"]
                matched_by_num = bool(re.search(rf"表\s*{tid}(?!\d)", title_loc))
                matched_by_ch = bool(ch and len(ch) >= 4 and ch in title_loc)
                if matched_by_num or matched_by_ch:
                    fetched_tids.add(tid)
                    normalized_reqs.append(AuditEvidenceRequest(
                        action="read_bid_table",
                        target=str(tid),
                        reason=f"auto_guard_blank_table_check: 表{tid}在Manifest中显示有{tbl['non_empty_rows']}行非空",
                    ))
                    auto_guards_triggered.append(f"blank_table:T{tid}")
                    if len(auto_guards_triggered) >= 4:
                        break

        # Auto-Guard 2 (Business Track): precision tiered blind-vision auto-queueing.
        # Pass A (exact physical target): pixel dimensions (WxH / W×H), candidate_id, explicit "第N张", or exact location.
        # Pass B (excerpt-scored chapter fallback): ONLY for OCR-conflict findings with no exact hit AND no specialist
        # vision request already queued in that chapter — picks best text-overlap image instead of blindly index 0!
        queued_vis_ids: set[str] = set()
        queued_vis_chapters: set[str] = set()
        for rq in normalized_reqs:
            if rq.action == "inspect_image_vision":
                im_rec, _ = corpus.resolve_image_record(rq.target)
                cid = im_rec["candidate_id"] if im_rec is not None else rq.target
                queued_vis_ids.add(cid)
                if im_rec is not None and im_rec.get("chapter"):
                    queued_vis_chapters.add(str(im_rec["chapter"]))

        auto_vis_cap = min(3, max_vision_calls)
        auto_vis_added = 0
        unmatched_ocr_findings: list[tuple[dict[str, Any], str]] = []

        def _queue_auto_vis(im: dict[str, Any], *, is_low_res: bool) -> None:
            nonlocal auto_vis_added
            cid = im["candidate_id"]
            queued_vis_ids.add(cid)
            if im.get("chapter"):
                queued_vis_chapters.add(str(im["chapter"]))
            fields = (
                ["证件类型", "全部文字", "图像清晰度"]
                if is_low_res
                else ["证照类型", "企业名称或姓名", "毕业学校与专业", "证书编号与有效期", "印章文字", "图像清晰度"]
            )
            normalized_reqs.append(AuditEvidenceRequest(
                action="inspect_image_vision",
                target=cid,
                neutral_fields=fields,
                reason="auto_guard_blind_vision_recheck",
            ))
            auto_guards_triggered.append(f"blind_vision:{cid}")
            auto_vis_added += 1

        # Pass A: Exact physical target match (low-res pixel alarms first so exact dimension hits never get starved!)
        ordered_candidates_for_vis = sorted(
            findings_for_auto_guards,
            key=lambda item: (
                0 if _LOW_RES_IMAGE_RE.search(f"{item.get('title') or ''} {item.get('detail') or ''}") else 1
            ),
        )
        for f in ordered_candidates_for_vis:
            if auto_vis_added >= auto_vis_cap:
                break
            blob = f"{f.get('title') or ''} {f.get('location') or ''} {f.get('detail') or ''}"
            is_ocr_conflict = bool(_OCR_CONFLICT_CUE_RE.search(blob))
            is_low_res = bool(_LOW_RES_IMAGE_RE.search(blob))
            if not (is_ocr_conflict or is_low_res):
                continue
            explicit_orders = {int(n) for n in re.findall(r"第\s*(\d+)\s*张(?:附图|扫描件|原图|图)?", blob)}
            matched_im = None
            for im in corpus.images:
                cid = im["candidate_id"]
                if cid not in corpus.image_bytes_by_key:
                    continue
                px = im["image_px"]
                px_hits = False
                if len(px) == 2 and px[0] and px[1]:
                    px_hits = (f"{px[0]}×{px[1]}" in blob) or (f"{px[0]}x{px[1]}" in blob.lower())
                if (
                    cid in blob
                    or px_hits
                    or (im["order_index"] in explicit_orders)
                    or (im["location"] and len(im["location"]) >= 6 and im["location"] in blob)
                ):
                    matched_im = im
                    break
            if matched_im is not None:
                if matched_im["candidate_id"] not in queued_vis_ids:
                    _queue_auto_vis(matched_im, is_low_res=is_low_res)
            elif is_ocr_conflict:
                unmatched_ocr_findings.append((f, blob))

        # Pass B: Excerpt-scored chapter fallback (ONLY when no specialist/Pass-A vision request covers that chapter!)
        def _cn_bigrams(text: str) -> set[str]:
            chars = re.sub(r"[\s，。；：、（）()【】\[\]\"'“”‘’]", "", _norm(text or ""))
            return {chars[i : i + 2] for i in range(max(0, len(chars) - 1))}

        for _f, blob in unmatched_ocr_findings:
            if auto_vis_added >= auto_vis_cap:
                break
            blob_grams = _cn_bigrams(blob)
            best_im = None
            best_score = -1
            for im in corpus.images:
                cid = im["candidate_id"]
                ch = str(im.get("chapter") or "")
                if (
                    cid in queued_vis_ids
                    or cid not in corpus.image_bytes_by_key
                    or not ch
                    or len(ch) < 4
                    or ch in queued_vis_chapters
                    or ch not in blob
                ):
                    continue
                im_grams = _cn_bigrams(f"{im.get('location') or ''} {im.get('redacted_excerpt') or ''}")
                score = len(blob_grams & im_grams)
                if score > best_score:
                    best_score = score
                    best_im = im
            if best_im is not None:
                _queue_auto_vis(best_im, is_low_res=False)

        # Auto-Guard 3 (Business Track): if a finding alleges missing credit/reputation query screenshot
        # and no tender search for credit clauses was emitted, auto-search real tender docs (zero cost)!
        has_credit_search = any(
            rq.action == "search_tender" and any(k in (rq.query or rq.target) for k in ("信用", "信誉"))
            for rq in normalized_reqs
        )
        missing_credit_finding = next(
            (
                f for f in findings_for_auto_guards
                if _MISSING_CREDIT_SITE_RE.search(f"{f.get('title') or ''} {f.get('detail') or ''}")
            ),
            None,
        )
        if not has_credit_search and corpus.tender_docs and missing_credit_finding is not None:
            # Extract explicit site keyword from the finding title if present (e.g. "未检出...：某网站")
            m_site = re.search(r"[:：]\s*([^\s。；;，,]{2,20})", str(missing_credit_finding.get("title") or ""))
            site_kw = f" {m_site.group(1)}" if m_site else ""
            normalized_reqs.append(AuditEvidenceRequest(
                action="search_tender",
                query=f"信誉要求 信用查询{site_kw} 失信被执行人 评审小组 查询",
                reason="auto_guard_credit_tender_clause",
            ))
            auto_guards_triggered.append("tender_credit_clause")

    # Separate fast local lookups from parallel blind vision calls
    # Prioritize vision requests directly tied to an emitted finding (so finding-backing scans never get starved!)
    findings_blob_all = " ".join(
        f"{f.get('title') or ''} {f.get('location') or ''} {f.get('detail') or ''}"
        for f in (findings_for_auto_guards or ())
    )
    results: list[dict[str, Any]] = []
    all_vision_reqs: list[AuditEvidenceRequest] = []
    for rq in normalized_reqs:
        if rq.action == "inspect_image_vision":
            all_vision_reqs.append(rq)
            continue
        if rq.action == "read_bid_section":
            res = corpus.read_bid_section(rq.target, mode=mode)
        elif rq.action == "read_bid_table":
            res = corpus.read_bid_table(rq.target, mode=mode, max_rows=120 if mode == "pricing" else 45)
        elif rq.action == "search_tender":
            res = corpus.search_tender(rq.query or rq.target, mode=mode, doc_id=rq.doc_id)
        elif rq.action == "read_tender_pages":
            res = corpus.read_tender_pages(rq.doc_id or rq.target, rq.start_page, rq.end_page, mode=mode)
        elif rq.action == "read_adjacent_images":
            res = corpus.read_adjacent_images(rq.target, radius=rq.radius)
        else:
            continue
        results.append({
            "action": rq.action,
            "target": rq.target or rq.query or rq.doc_id,
            "reason": rq.reason,
            "result": res,
        })

    def _vis_priority(rq: AuditEvidenceRequest) -> int:
        if rq.reason.startswith("auto_guard"):
            return 0
        im_rec, _ = corpus.resolve_image_record(rq.target)
        loc = str((im_rec or {}).get("location") or "")
        ch = str((im_rec or {}).get("chapter") or "")
        if any(k in (rq.reason or "") for k in ("不一致", "冲突", "模糊", "偏差")):
            if (loc and loc in findings_blob_all) or (ch and len(ch) >= 4 and ch in findings_blob_all):
                return 0
            return 1
        return 2

    all_vision_reqs.sort(key=_vis_priority)
    vision_reqs = all_vision_reqs[:max_vision_calls]

    vision_cost_cny = 0.0
    vision_calls_run = 0
    if vision_reqs and mode == "business":
        def _run_one_vision(rq: AuditEvidenceRequest) -> dict[str, Any]:
            im_rec, raw_bytes = corpus.resolve_image_record(rq.target)
            if im_rec is None or not raw_bytes:
                return {
                    "action": "inspect_image_vision",
                    "target": rq.target,
                    "reason": rq.reason,
                    "result": {"status": "not_found", "error": f"未找到附图原图字节 {rq.target}"},
                }
            vres = blind_vision_recheck(
                raw_bytes,
                rq.neutral_fields,
                primary_ocr_engine=corpus.primary_ocr_engine,
                forbidden_tokens=forbidden_blind_tokens,
                store=store,
                vision_caller=vision_caller,
            )
            return {
                "action": "inspect_image_vision",
                "target": im_rec["candidate_id"],
                "location": corpus._transform_text(im_rec["location"], "business"),
                "px": im_rec["image_px"],
                "reason": rq.reason,
                "result": vres,
            }

        with ThreadPoolExecutor(max_workers=min(4, len(vision_reqs))) as pool:
            vis_out = list(pool.map(_run_one_vision, vision_reqs))
        for item in vis_out:
            results.append(item)
            r_dict = item.get("result") or {}
            if r_dict.get("status") == "ok":
                vision_calls_run += 1
                vision_cost_cny += float(r_dict.get("cost_cny") or 0.0)

    # Attach entity USCC corroboration fact (zero-cost) on business track when available
    if mode == "business":
        corrob = _entity_uscc_corroboration(corpus)
        if corrob:
            results.append({
                "action": "programmatic_entity_corroboration",
                "target": "dominant_uscc",
                "reason": "统一社会信用代码跨证照互证",
                "result": corrob,
            })

    meta = {
        "mode": mode,
        "requests_executed": len(results),
        "vision_calls": vision_calls_run,
        "vision_cost_cny": round(vision_cost_cny, 6),
        "auto_guards": auto_guards_triggered,
        "duration_ms": int((perf_counter() - t0) * 1000),
    }
    return results, meta


# ---------------------------------------------------------------------------
# Pillar 4: Split-Track Fast Arbiters (Business Arbiter + Anonymous Pricing Arbiter)
# ---------------------------------------------------------------------------

BUSINESS_ARBITER_INSTRUCTIONS = (
    "你是成品审标【跨专窗终审统筹官】（仅统筹非报价业务发现，严禁涉及真实投标金额）。\n"
    "各专窗（证照信誉、人员社保、业绩合同、商务与技术正文）已完成自主查证；你的职责是做轻量、客观的跨专窗汇总裁决：\n"
    "1. 【红线双向准入】：仅当同时满足①对应招标明确否决/废标条款、②有实锤证据时给 `final_severity='blocker'`。"
    "DOCX 原生正文/表格与 `verified_tender_citations` 本身即原生原文实锤（不得以未看原图拒绝提级）；扫描件 OCR 争议须有原图复核或跨证照互证。"
    "发现一轮误降的真否决项须提级为 `blocker`；一般填报矛盾/目录页码/描述瑕疵不得给 `blocker`。\n"
    "2. 【电子签章合并】：封面/报价函/承诺书/授权书等常规待签字盖章留空一律合并为至多 1 条 `downgraded_info`，其余标 `merged_duplicate`（招标明文要求注册证书手写本人签名的特例除外）。\n"
    "3. 【实证尊重与误报剔除】：\n"
    "   - 盲态视觉原图复核确认与标书一致、或官方截图 `*` 脱敏星号首尾字与原图一致 → `false_positive_dismissed`；\n"
    "   - 视觉复核确认与原图确实不符 → `confirmed_defect`；视觉引擎失败/未复看时不得无据撤销；\n"
    "   - 仅来自压字/弯曲/旋转圆形公章（无清晰印刷体落款）的名称差异，若封面/报告编号/统一社会信用代码已一致 → `false_positive_dismissed`；\n"
    "   - 极小字截图双视觉读数互异（三方不一致）且信用代码一致、无实质失信记录 → `false_positive_dismissed` 或至多 `downgraded_info`；\n"
    "   - 招标原文写明某信用查询“由评审小组查询” → 撤销缺图误报；表格非空仅用于推翻“空白/未填”误报，不可将业绩范围缺口降级。\n"
    "4. 【跨专窗去重与净输出】：不同专窗报出的同一对象同一缺陷保留信息最全的 1 条，其余标 `merged_duplicate`（填 `merged_into_id`）；"
    "无异常的通过项标 `passed_check_dropped`；用户可见文本使用自然业务中文，严禁出现内部编号（`F1`/`LB1`/`LP1`/`AP1`/`img_001`）。"
    "思考简短直接，逐条裁决后即输出 JSON。\n"
)

PRICING_ARBITER_INSTRUCTIONS = (
    "你是成品审标【独立匿名报价终审裁判】（严禁涉及投标人/项目/人员实名信息）。\n"
    "输入包含：\n"
    "- `local_deterministic_candidates`（ID 为 `LP1`、`LP2`…）：本地规则正则生成的报价候选警报，注意本地正则极易把条款序号（如“1.本清单...”）、分线汇总小计、分层明细重复相加或发包人甲供材表（合计0）误判为总报价不一致或加总错误！\n"
    "- `llm_pricing_candidates`（ID 为 `AP1`、`AP2`…）：匿名报价专窗第 1 轮输出的候选发现；\n"
    "- `fetched_evidence`：刚刚调取的匿名原始报价表、综合单价分析表及招标盖章清单页。\n\n"
    "严格算术与合并纪律：\n"
    "1. **精确逐位验算（严禁心算错位或四舍五入估算）**：所有小数加减乘除（含 `AP#` 详情与建议中推算的税额 `含税价 - 不含税价`、`不含税价 × 税率`、各分部/分项税额之和与汇总表税额的差额、暂列金额或单列费用×税率）必须对齐小数点逐位精确核对，发现 `AP#` 中推导数字或大写金额有哪怕 1 元误差时，必须在 `refined_detail` 与 `refined_suggestion` 中一并更正！\n"
    "2. **同因合并**：同一根因引发的连带问题（例如汇总表含某笔暂列金额或单列费用、而分项清单未列该项，恰好导致汇总表税额与分项税额合计相差该费用×税率）应合并为 **1 条**结构完整、因果清楚的发现，不要拆成 2 条重复预警。\n"
    "3. 请对每条 `LP#`（写入 `local_verdicts`）和每条 `AP#`（写入 `llm_verdicts`）给出绝对语义裁决：\n"
    "   - `false_positive_dismissed`：确凿误报（如条款序号 1. 被当成 1.00 元、把汇总行与明细行重复相加、把分部小计当总价冲突、把发包人提供设备材料表 0 元当成零元总报价），在 `rationale` 给出精确数字与表号推翻依据；\n"
    "   - `downgraded_info`：非总报价错漏但有口径核对价值（如甲供材表填0需确认口径、称谓差异或分档边界提示）；\n"
    "   - `confirmed_defect`：确凿有效的报价/定额/数量/税额缺陷（如定额子目与项目特征明显不符、综合单价子目工程量与主清单数量矛盾、税额或暂列/暂估价口径冲突）；\n"
    "   - `merged_duplicate`：与另一条（填 `merged_into_id`）重复；\n"
    "   - `passed_check_dropped`：核对一致、无需修改的通过项，不留待处理清单。\n"
    "4. 如刚调取的表格或招标盖章清单新发现了第 1 轮尚未列出的实锤定额/数量/口径缺陷，请写入 `new_findings`（经精确验算后输出）。\n"
    "5. 严禁把匿名占位符 `[投标单位]`/`[本项目]` 误报为漏填；面向用户的 `refined_title`/`refined_detail`/`refined_suggestion` 严禁出现内部候选编号（如 `LP1`、`AP1`）。\n"
    "6. **思考极简纪律**：仅对存在争议的候选条目与关键合计行做必要逐位验算，禁止在思考中逐行抄写或重复验算全部正常清单行，算清关键差额后立即输出 JSON。"
)


def run_business_arbiter(
    *,
    business_findings: list[dict[str, Any]],
    fetched_evidence: list[dict[str, Any]],
    tender_veto_excerpts: list[str],
    call_llm: Callable[..., tuple[Any, dict[str, Any]]],
    store: LocalStore,
    source_format: str = "",
    db: Any = None,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run Business Final Arbiter (low-effort thinking) with hard pricing-leak gate & ID-indexed verdicts."""
    if not business_findings and not fetched_evidence:
        return [], {"status": "skipped", "reason": "no_candidates", "cost_cny": 0.0}

    indexed_candidates: list[dict[str, Any]] = []
    id_to_orig: dict[str, dict[str, Any]] = {}
    for i, f in enumerate(business_findings, 1):
        fid = f"F{i}"
        id_to_orig[fid] = f
        safe_title, _ = redact_bid_pricing_text(str(f.get("title") or ""))
        safe_loc, _ = redact_bid_pricing_text(str(f.get("location") or ""))
        safe_detail, _ = redact_bid_pricing_text(str(f.get("detail") or ""))
        safe_snip, _ = redact_bid_pricing_text(str(f.get("snippet") or ""))
        entry: dict[str, Any] = {
            "finding_id": fid,
            "check_id": str(f.get("check_id") or ""),
            "source": str(f.get("source") or ""),
            "basis": str(f.get("basis") or ""),
            "severity": str(f.get("severity") or "warning"),
            "title": safe_title[:180],
            "location": safe_loc[:180],
            "detail": safe_detail[:600],
        }
        if safe_snip.strip():
            entry["snippet"] = safe_snip[:200]
        raw_cites = f.get("tender_citations") or []
        if raw_cites and not f.get("tender_reference_unverified"):
            entry["verified_tender_citations"] = [
                {
                    "source_id": str(c.get("source_id") or "")[:60],
                    "quote": redact_bid_pricing_text(str(c.get("quote") or ""))[0][:200],
                }
                for c in raw_cites[:4]
                if isinstance(c, dict) and str(c.get("quote") or "").strip()
            ]
        indexed_candidates.append(entry)

    payload: dict[str, Any] = {
        "bid_source_format": (source_format or "unknown").strip().lower(),
        "tender_veto_summary": [redact_bid_pricing_text(str(x))[0][:600] for x in (tender_veto_excerpts or ())[:12]],
        "candidate_findings": indexed_candidates,
        "fetched_evidence": fetched_evidence,
    }
    # Mandatory hard pricing-leak gate before leaving process!
    verify_no_bid_pricing_leaked(payload)

    # Enable low-effort thinking with generous output budget so veto promotion, masked-name matching
    # (e.g. `*` placeholders), and 1-hop fetched table cross-checks are verified accurately without truncation.
    parsed, meta = call_llm(
        store=store,
        db=db,
        operation="business_arbiter",
        payload=payload,
        instructions=BUSINESS_ARBITER_INSTRUCTIONS,
        schema=BusinessArbiterOutput,
        max_output_tokens=24000,
        timeout_seconds=150,
        thinking_mode="enabled",
        http_caller=http_caller,
    )

    if business_findings and not parsed.verdicts and not parsed.new_findings:
        meta = dict(meta)
        meta["status"] = "fallback"
        meta["reason"] = "empty_verdicts"
        return list(business_findings), meta

    verdict_map = {v.finding_id: v for v in parsed.verdicts}
    final_list: list[dict[str, Any]] = []
    dismissed: list[dict[str, Any]] = []
    merged_dups: list[dict[str, Any]] = []
    downgraded: list[dict[str, Any]] = []

    for fid, orig in id_to_orig.items():
        v = verdict_map.get(fid)
        if v is None:
            # Safe default: never silently lose an unaddressed candidate
            final_list.append(orig)
            continue
        if v.status in {"false_positive_dismissed", "passed_check_dropped"}:
            dismissed.append({
                "finding_id": fid,
                "status": v.status,
                "title": orig.get("title", ""),
                "orig_severity": orig.get("severity", ""),
                "rationale": v.rationale,
            })
            continue
        if v.status == "merged_duplicate":
            merged_dups.append({
                "finding_id": fid,
                "merged_into_id": v.merged_into_id,
                "dropped_title": orig.get("title", ""),
                "rationale": v.rationale,
            })
            continue

        updated = dict(orig)
        if v.status == "downgraded_info":
            if updated.get("severity") != "info":
                downgraded.append({
                    "finding_id": fid,
                    "title": orig.get("title", ""),
                    "from": orig.get("severity", ""),
                    "to": "info",
                    "rationale": v.rationale,
                })
            updated["severity"] = "info"
        elif v.final_severity in {"blocker", "warning", "info"}:
            if v.final_severity != orig.get("severity"):
                downgraded.append({
                    "finding_id": fid,
                    "title": orig.get("title", ""),
                    "from": orig.get("severity", ""),
                    "to": v.final_severity,
                    "rationale": v.rationale,
                })
            updated["severity"] = v.final_severity

        if v.refined_title.strip():
            updated["title"] = v.refined_title.strip()
        if v.refined_location.strip():
            updated["location"] = v.refined_location.strip()
        if v.refined_detail.strip():
            updated["detail"] = v.refined_detail.strip()
        if v.refined_suggestion.strip():
            updated["suggestion"] = v.refined_suggestion.strip()
        updated["arbiter_verified"] = True
        final_list.append(updated)

    for nf in parsed.new_findings:
        final_list.append({
            "check_id": nf.check_id,
            "category": "ai_semantics" if nf.check_id == "ai_body_semantics" else "proof_ocr",
            "source": "evidence_1hop_arbiter",
            "severity": nf.severity,
            "title": nf.title.strip(),
            "location": nf.location.strip(),
            "detail": nf.detail.strip(),
            "snippet": nf.snippet.strip(),
            "suggestion": nf.suggestion.strip() or "请对照招标及投标原件核对并修正。",
            "arbiter_verified": True,
        })

    meta = dict(meta)
    meta["input_count"] = len(business_findings)
    meta["output_count"] = len(final_list)
    meta["dismissed_count"] = len(dismissed)
    meta["merged_count"] = len(merged_dups)
    meta["downgraded_count"] = len(downgraded)
    meta["new_findings_count"] = len(parsed.new_findings)
    meta["dismissed"] = dismissed
    meta["merged_duplicates"] = merged_dups
    meta["downgraded"] = downgraded
    meta["summary_note"] = parsed.summary_note
    return final_list, meta


def run_pricing_arbiter(
    *,
    local_pricing_findings: list[dict[str, Any]],
    llm_pricing_findings: list[dict[str, Any]],
    fetched_evidence: list[dict[str, Any]],
    anonymize_value: Callable[[Any], Any],
    verify_no_identity_leaked: Callable[[dict[str, Any]], None],
    restore_display_text: Callable[[str], str],
    call_llm: Callable[..., tuple[Any, dict[str, Any]]],
    store: LocalStore,
    db: Any = None,
    http_caller: Callable[[str, dict, str, int], bytes] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Run strictly anonymized Pricing Arbiter to verify local blockers, 1-hop BOQ lookups, and Round-1 pricing math."""
    has_local_risk = any(
        f.get("severity") in {"blocker", "warning"} for f in (local_pricing_findings or ())
    )
    if not fetched_evidence and not has_local_risk and not llm_pricing_findings:
        return list(llm_pricing_findings), {}, {"status": "skipped", "reason": "no_conflicts_or_requests", "cost_cny": 0.0}

    local_candidates: list[dict[str, Any]] = []
    local_id_map: dict[str, dict[str, Any]] = {}
    for i, lf in enumerate(local_pricing_findings or (), 1):
        lid = str(lf.get("candidate_id") or f"LP{i}")
        local_id_map[lid] = lf
        local_candidates.append({
            "finding_id": lid,
            "severity": str(lf.get("severity") or "warning"),
            "title": str(lf.get("title") or ""),
            "location": str(lf.get("location") or ""),
            "detail": str(lf.get("detail") or "")[:600],
        })

    llm_candidates: list[dict[str, Any]] = []
    llm_id_map: dict[str, dict[str, Any]] = {}
    for i, af in enumerate(llm_pricing_findings or (), 1):
        aid = f"AP{i}"
        llm_id_map[aid] = af
        llm_candidates.append({
            "finding_id": aid,
            "severity": str(af.get("severity") or "warning"),
            "title": str(af.get("title") or ""),
            "location": str(af.get("location") or ""),
            "detail": str(af.get("detail") or "")[:600],
            "snippet": str(af.get("snippet") or "")[:240],
            "suggestion": str(af.get("suggestion") or "")[:280],
        })

    payload = anonymize_value({
        "local_deterministic_candidates": local_candidates,
        "llm_pricing_candidates": llm_candidates,
        "fetched_evidence": fetched_evidence,
    })
    # Mandatory hard identity-leak gate before leaving process!
    verify_no_identity_leaked(payload)

    # Always enable low-effort thinking for Pricing Arbiter so multi-digit decimal arithmetic
    # (VAT reconciliation, multi-line sums) is verified step-by-step instead of miscalculated mentally!
    parsed, meta = call_llm(
        store=store,
        db=db,
        operation="pricing_arbiter",
        payload=payload,
        instructions=PRICING_ARBITER_INSTRUCTIONS,
        schema=PricingArbiterOutput,
        max_output_tokens=20000,
        timeout_seconds=150,
        thinking_mode="enabled",
        http_caller=http_caller,
    )

    if (local_candidates or llm_candidates) and not parsed.local_verdicts and not parsed.llm_verdicts and not parsed.new_findings:
        meta = dict(meta)
        meta["status"] = "fallback"
        meta["reason"] = "empty_verdicts"
        return list(llm_pricing_findings), {}, meta

    local_actions: dict[str, dict[str, Any]] = {}
    for v in parsed.local_verdicts:
        if v.finding_id in local_id_map:
            local_actions[v.finding_id] = {
                "status": v.status,
                "final_severity": v.final_severity,
                "rationale": restore_display_text(v.rationale),
                "orig_title": str(local_id_map[v.finding_id].get("title") or ""),
            }

    llm_vmap = {v.finding_id: v for v in parsed.llm_verdicts}
    final_llm_findings: list[dict[str, Any]] = []
    dismissed_llm: list[dict[str, Any]] = []
    for aid, orig in llm_id_map.items():
        v = llm_vmap.get(aid)
        if v is None:
            final_llm_findings.append(orig)
            continue
        if v.status in {"false_positive_dismissed", "passed_check_dropped", "merged_duplicate"}:
            dismissed_llm.append({
                "finding_id": aid,
                "status": v.status,
                "title": orig.get("title", ""),
                "rationale": restore_display_text(v.rationale),
            })
            continue
        updated = dict(orig)
        if v.status == "downgraded_info":
            updated["severity"] = "info"
        elif v.final_severity in {"blocker", "warning", "info"}:
            updated["severity"] = v.final_severity
        if v.refined_title.strip():
            updated["title"] = restore_display_text(v.refined_title.strip())
        if v.refined_location.strip():
            updated["location"] = restore_display_text(v.refined_location.strip())
        if v.refined_detail.strip():
            updated["detail"] = restore_display_text(v.refined_detail.strip())
        if v.refined_suggestion.strip():
            updated["suggestion"] = restore_display_text(v.refined_suggestion.strip())
        updated["arbiter_verified"] = True
        final_llm_findings.append(updated)

    for nf in parsed.new_findings:
        final_llm_findings.append({
            "check_id": "pricing_and_arithmetic",
            "category": "pricing",
            "source": "anonymous_pricing_llm",
            "dimension": nf.dimension,
            "severity": nf.severity,
            "title": restore_display_text(nf.title.strip()),
            "location": restore_display_text(nf.location.strip()) or "报价表",
            "detail": restore_display_text(nf.detail.strip()),
            "snippet": _clean_line(restore_display_text(nf.snippet), 220),
            "suggestion": restore_display_text(nf.suggestion.strip() or "请对照招标报价格式及工程量清单核对并修正。"),
            "arbiter_verified": True,
        })

    meta = dict(meta)
    meta["local_overturned_count"] = sum(
        1 for a in local_actions.values() if a["status"] in {"false_positive_dismissed", "passed_check_dropped", "merged_duplicate"}
    )
    meta["local_downgraded_count"] = sum(1 for a in local_actions.values() if a["status"] == "downgraded_info")
    meta["llm_dismissed_count"] = len(dismissed_llm)
    meta["new_findings_count"] = len(parsed.new_findings)
    meta["local_actions"] = local_actions
    meta["summary_note"] = restore_display_text(parsed.summary_note)
    return final_llm_findings, local_actions, meta
