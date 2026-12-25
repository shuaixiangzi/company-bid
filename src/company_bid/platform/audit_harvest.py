"""Audit-to-Library Reverse Harvesting ("审标即建库").

Extracts verified qualifications, performance contracts, and key personnel proof bundles
directly from a completed Standalone Final Bid Audit and saves them into the shared
company archive with automatic SHA-256 deduplication and full provenance tracking.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
from io import BytesIO
import json
import logging
import math
from pathlib import Path
import re
import tempfile
from typing import Any
import unicodedata

from PIL import Image
from pypdf import PdfReader, PdfWriter

from ..storage import LocalStore
from .bid_proof_auditor import extract_bid_proof_candidates
from .db import Database, NotFound
from .final_bid_audit import FinalBidValidationError
from .library_m3 import Library, MaterialWrite
from .standalone_llm_auditor import _parse_iso_date
from .uploads import IncomingFile, LibraryProblem, safe_filename

logger = logging.getLogger(__name__)

_MAX_RANGE_SPAN = 120
_MAX_PDF_SLICE_PAGES = 120
_MAX_BUNDLE_IMAGES = 120
_MAX_SINGLE_IMAGE_PIXELS = 17_000_000
_MAX_CONVERT_IMAGE_PIXELS = 16_000_000
_BUNDLE_MAX_EDGE = 2400
_MAX_NATIVE_PERSONNEL_PAGES = 12
MAX_BATCH_HARVEST_CASES = 20

_PAGE_RANGE_RE = re.compile(
    r"第\s*(\d{1,4})\s*页?\s*(?:[-~～至到—－]\s*第?\s*(\d{1,4})\s*)?页"
)
_PAGE_LIST_RE = re.compile(r"第\s*(\d{1,4}(?:\s*[、,，]\s*\d{1,4})+)\s*页")
_PLAIN_P_RE = re.compile(
    r"(?<![A-Za-z0-9])P(\d{1,4})(?:\s*[-~～至—－]\s*P?(\d{1,4}))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BARE_NUM_RANGE_RE = re.compile(r"^\s*(\d{1,4})(?:\s*[-~～至—－]\s*(\d{1,4}))?\s*$")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

_DOCX_FIG_RE = re.compile(r"图\s*(\d{1,4})(?:\s*[-~～至—－]\s*图?\s*(\d{1,4}))?")
_DOCX_ZHANG_RE = re.compile(
    r"第\s*(\d{1,4})(?:\s*[-~～至—－]\s*(\d{1,4}))?\s*张附?图"
)
_DOCX_IMG_RE = re.compile(r"img_0*(\d{1,4})", re.IGNORECASE)

_PERSONNEL_PAGE_KW_RE = re.compile(r"证书|社保|养老|劳动合同|身份证|资格|职称|注册")
_TOC_DOT_LEADER_RE = re.compile(r"[\.·…]{6,}")
_ROSTER_PAGE_RE = re.compile(
    r"目\s*录|人员(?:一览|汇总|总)表|拟(?:投入|派|安排)[^\n]{0,8}人员[^\n]{0,4}表|"
    r"项目管理机构人员一览|主要人员(?:情况)?表"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_OCR_COORD_BLOCK_RE = re.compile(r"<\|(?:box|det)\|>.*?<\|/(?:box|det)\|>", re.IGNORECASE | re.DOTALL)
_OCR_MARKUP_TAG_RE = re.compile(r"<\|/?(?:ref|det|box|grounding|page)[^|>]*\|>", re.IGNORECASE)
_MEANINGFUL_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fffA-Za-z]")
_PURE_NUM_PUNCT_RE = re.compile(r"^[\d\s\-_./,:;，。；：()（）【】\[\]·]+$")
_PAREN_QUALIFIER_RE = re.compile(r"[（(][^（）()]{1,48}[）)]")
_PM_PERF_TAG_RE = re.compile(r"(?:^【项目经理业绩】\s*|\s*[（(【]项目经理业绩[）)】]$)")
_PERF_GENERIC_CONTRACT_SUFFIXES = (
    "建设工程施工合同",
    "工程施工合同",
    "技术服务合同",
    "技术开发合同",
    "技术咨询合同",
    "施工合同",
    "服务合同",
    "采购合同",
    "买卖合同",
    "委托合同",
)
_LOGICAL_STRIP_RE = re.compile(
    r"[\s（）()【】\[\]{}·、，,。.\-—－_：:；;/／\\|\"'“”‘’]+"
)
_QUAL_LOGICAL_SUFFIXES = ("副本", "正本", "扫描件")
_CERT_HINT_RE = re.compile(
    r"证书|资质|职称|工程师|建造师|安全(?:生产|员)|CP[L]?[1-4]|NACE|AMPP|注册|执业|上岗|特种|学历|学位|毕业",
    re.IGNORECASE,
)
_NON_CERT_DOC_RE = re.compile(r"身份证|社[会]?保|参保|缴费|养老|官网查询|查询(?:页面|截图)|劳动合同|聘用合同|简历")
_FINGERPRINT_EXCLUDED_FACT_KEYS = frozenset({"source_bid_label", "source_filename", "filename"})

_PUBLIC_ITEM_FIELDS = (
    "harvest_id",
    "kind",
    "category",
    "title",
    "group_key",
    "group_title",
    "audit_status",
    "audit_status_label",
    "recommended",
    "already_in_library",
    "existing_material_id",
    "duplicate_in_batch",
    "duplicate_of_harvest_id",
    "same_logical_in_library",
    "same_logical_in_batch",
    "same_logical_note",
    "valid_through",
    "pages",
    "page_count",
    "truncated",
    "location",
    "summary",
    "filename",
    "format",
    "size_bytes",
    "sha256",
    "tags",
)


class _PdfSliceResult(bytes):
    """Sliced PDF bytes that also unpack as ``(bytes, actual_pages, truncated)``.

    Existing callers can keep treating the result as raw PDF bytes; harvest callers
    unpack the three-tuple contract.
    """

    pages: list[int]
    truncated: bool

    def __new__(cls, data: bytes, pages: list[int], truncated: bool):
        obj = super().__new__(cls, data)
        obj.pages = pages
        obj.truncated = truncated
        return obj

    def __iter__(self):
        yield bytes(self)
        yield self.pages
        yield self.truncated

    def __getitem__(self, item):
        if isinstance(item, (int, slice)):
            return (bytes(self), self.pages, self.truncated)[item]
        return super().__getitem__(item)


def _extract_page_numbers(locations: list[str] | str) -> list[int]:
    """Parse 1-based page numbers/ranges from audit location strings.

    Supports ``第35-61页``, ``第35－61页``, ``第35页至第61页``, ``第35、36、37页``,
    ``P18-P20`` and bare numeric strings like ``117`` or ``120-122``. Text with Chinese
    context (e.g. ``表32``, ``图12``, ``2025年``) never falls back to bare numbers.
    """
    texts = [locations] if isinstance(locations, str) else list(locations or [])
    pages: list[int] = []
    for raw in texts:
        s = str(raw or "").strip()
        if not s:
            continue
        matched_any = False
        for m in _PAGE_RANGE_RE.finditer(s):
            matched_any = True
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else start
            if 1 <= start <= end <= 2000 and (end - start) <= _MAX_RANGE_SPAN:
                pages.extend(range(start, end + 1))
        for m in _PAGE_LIST_RE.finditer(s):
            matched_any = True
            for num in re.findall(r"\d{1,4}", m.group(1)):
                val = int(num)
                if 1 <= val <= 2000:
                    pages.append(val)
        for m in _PLAIN_P_RE.finditer(s):
            matched_any = True
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else start
            if 1 <= start <= end <= 2000 and (end - start) <= _MAX_RANGE_SPAN:
                pages.extend(range(start, end + 1))
        if matched_any:
            continue
        if _CJK_RE.search(s):
            continue
        for part in re.split(r"[,，、/\s]+", s):
            mb = _BARE_NUM_RANGE_RE.fullmatch(part)
            if not mb:
                continue
            start = int(mb.group(1))
            end = int(mb.group(2)) if mb.group(2) else start
            if 1 <= start <= end <= 2000 and (end - start) <= _MAX_RANGE_SPAN:
                pages.extend(range(start, end + 1))
    return sorted(dict.fromkeys(pages))


def _extract_docx_image_indices(locations: list[str] | str) -> list[int]:
    """Parse 1-based embedded DOCX image indices/ranges such as ``图6``, ``图87-图109`` or ``img_018``."""
    texts = [locations] if isinstance(locations, str) else list(locations or [])
    indices: set[int] = set()
    for raw in texts:
        s = str(raw or "")
        if not s.strip():
            continue
        for pat in (_DOCX_FIG_RE, _DOCX_ZHANG_RE, _DOCX_IMG_RE):
            for m in pat.finditer(s):
                start = int(m.group(1))
                end = int(m.group(2)) if m.lastindex == 2 and m.group(2) else start
                if 1 <= start <= end <= 9999 and (end - start) <= _MAX_RANGE_SPAN:
                    indices.update(range(start, end + 1))
    return sorted(indices)


def _safe_harvest_filename(stem: str, ext: str) -> str:
    clean_ext = re.sub(r"[^a-z0-9]+", "", str(ext or "").lower()) or "bin"
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f%]+', "_", str(stem or ""))
    s = s.strip().rstrip(". ").strip()
    s = s[:60].strip().rstrip(". ")
    if not s or s in {".", ".."}:
        s = "证明原件"
    if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\..*)?", s):
        s = "_" + s
    name = f"{s}.{clean_ext}"
    try:
        return safe_filename(name)
    except LibraryProblem:
        return f"证明原件.{clean_ext}"


def _import_key_for_sha(sha: str) -> str:
    return hashlib.sha256(f"harvest:{sha}".encode("utf-8")).hexdigest()


def _status_label(kind: str, status: str) -> str:
    s = str(status or "").strip()
    if kind == "qualification":
        return {
            "pass": "核验通过",
            "expired": "已过期",
            "warning": "需人工核对",
            "fail": "核验未通过",
        }.get(s, "待核对")
    if kind == "performance":
        return {
            "preliminary_pass": "初筛通过",
            "needs_review": "需人工核对",
            "likely_unqualified": "疑似不符",
        }.get(s, "待核对")
    if kind == "personnel":
        return {
            "pass": "核验通过",
            "warning": "需人工核对",
            "fail": "核验未通过",
        }.get(s, "待核对")
    return "待核对"


def _normalize_logical_name(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _LOGICAL_STRIP_RE.sub("", s)


def _has_raw_ocr_markup(text: str) -> bool:
    return bool(_OCR_MARKUP_TAG_RE.search(str(text or "")))


def _clean_fact_text(raw: Any, *, max_len: int = 180) -> str:
    s = str(raw or "")
    s = _OCR_COORD_BLOCK_RE.sub(" ", s)
    s = _OCR_MARKUP_TAG_RE.sub(" ", s)
    s = _CONTROL_CHARS_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:max_len].strip()


def _sanitize_harvest_title(raw: str) -> str:
    cleaned = _clean_fact_text(raw, max_len=180)
    return cleaned.strip(" ;；:：,，.。")


def _is_junk_harvest_title(kind: str, raw: str, cleaned: str) -> bool:
    if _has_raw_ocr_markup(raw):
        return True
    if not cleaned or _PURE_NUM_PUNCT_RE.fullmatch(cleaned):
        return True
    meaningful = len(_MEANINGFUL_CHAR_RE.findall(cleaned))
    if kind == "performance":
        return meaningful < 4
    if kind == "qualification":
        return meaningful < 2
    if kind == "personnel":
        return meaningful < 2
    return False


def _extract_personnel_facts_from_audit(
    ps: dict[str, Any],
    name: str,
    locs: list[str],
) -> dict[str, Any]:
    """Derive clean certificate names, title level, and labor-contract flag from audit metadata."""
    notes = [str(n or "") for n in (ps.get("notes") or []) if n]
    raw_sources: list[str] = []
    for key in ("matched_certs", "certificates", "cert_names"):
        val = ps.get(key)
        if isinstance(val, (list, tuple)):
            raw_sources.extend(str(x or "") for x in val if x)
    raw_sources.extend(locs)
    combined_all = "\n".join([*raw_sources, *notes])
    has_labor = "劳动合同" in combined_all or "聘用合同" in combined_all

    certs: list[str] = []
    seen_norm: set[str] = set()
    nm = str(name or "").strip()
    for raw in raw_sources:
        s = _clean_fact_text(raw, max_len=240)
        if not s:
            continue
        candidate = ""
        # Patterns like "2.项目经理及技术负责人资质证明（项目经理—付春辉）二级建造师注册证书"
        # or "2.项目经理及技术负责人资质证明（付春辉NACE CP2证书）"
        m_after = re.search(r"[）)]\s*([^（）()]{2,60})$", s)
        if m_after and _CERT_HINT_RE.search(m_after.group(1)):
            candidate = m_after.group(1).strip()
        if not candidate:
            for m_in in re.finditer(r"[（(]([^（）()]{2,60})[）)]", s):
                inside = m_in.group(1).strip()
                if _CERT_HINT_RE.search(inside) and not _NON_CERT_DOC_RE.search(inside):
                    candidate = inside
                    break
        if not candidate and _CERT_HINT_RE.search(s) and not _NON_CERT_DOC_RE.search(s):
            # Strip leading chapter number and take trailing segment after whitespace
            tail = re.sub(r"^\d+(?:\.\d+)*[.、\s]*", "", s).strip()
            parts = re.split(r"[\s·/／]+", tail)
            for seg in reversed(parts):
                if _CERT_HINT_RE.search(seg) and not _NON_CERT_DOC_RE.search(seg):
                    candidate = seg.strip()
                    break
        if not candidate:
            continue
        if nm:
            candidate = candidate.replace(nm, "").strip(" —－-·:：、")
        candidate = re.sub(r"^(?:项目经理|技术负责人|安全负责人|安全员|施工员|技术员|现场人员)[—－\-:：\s]*", "", candidate).strip()
        candidate = re.sub(r"第\s*\d+(?:\s*[-~～至]\s*\d+)?\s*(?:页|张附图?)", "", candidate).strip("（）() —－-·")
        if not candidate or len(candidate) < 2 or _NON_CERT_DOC_RE.search(candidate):
            continue
        norm = _normalize_logical_name(candidate)
        if norm and norm not in seen_norm:
            seen_norm.add(norm)
            certs.append(candidate[:48])

    out: dict[str, Any] = {}
    if has_labor:
        out["has_labor_contract"] = True
    if certs:
        joined = ""
        for cert in certs:
            cand = f"{joined}、{cert}" if joined else cert
            if len(cand) > 180:
                break
            joined = cand
        if joined:
            out["certificate_name"] = joined
    # Highest professional title grade conservatively from audit locations/notes
    for token, level in (
        ("正高", "正高级"),
        ("教授级高工", "正高级"),
        ("高级工程师", "高级"),
        ("高级职称", "高级"),
        ("高工", "高级"),
        ("中级工程师", "中级"),
        ("中级职称", "中级"),
        ("助理工程师", "初级"),
        ("初级职称", "初级"),
    ):
        if token in combined_all:
            out["certificate_level"] = level
            break
    return out


def _safe_float_value(raw: Any) -> float | None:
    """Best-effort numeric conversion that tolerates dirty audit fields."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if math.isfinite(value) else None
    if not isinstance(raw, str):
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        return value if math.isfinite(value) else None
    text = unicodedata.normalize("NFKC", raw).strip()
    if not text:
        return None
    compact = re.sub(r"\s+", "", text).replace(",", "").replace("，", "")
    match = re.search(r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)", compact)
    if not match:
        return None
    try:
        value = float(match.group(0))
    except (TypeError, ValueError, OverflowError):
        return None
    tail = compact[match.end():]
    if "亿" in tail:
        value *= 10000.0
    elif "万" not in tail and "元" in tail:
        value /= 10000.0
    return value if math.isfinite(value) else None


def _normalize_valid_through(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    text = unicodedata.normalize("NFKC", str(raw)).strip()
    if not text:
        return ""
    try:
        parsed = _parse_iso_date(text)
    except Exception:
        parsed = None
    if isinstance(parsed, datetime):
        return parsed.date().isoformat()
    if isinstance(parsed, date):
        return parsed.isoformat()
    return re.sub(r"\s+", "", text).lower()


def _normalize_amount_for_key(value: Any) -> str:
    amount = _safe_float_value(value)
    if amount is None:
        return ""
    return format(amount, ".10g")


def _normalize_fingerprint_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return _normalize_amount_for_key(value) or str(value)
    text = unicodedata.normalize("NFKC", str(value)).strip().lower()
    return re.sub(r"\s+", " ", text)


def _content_fingerprint(
    *,
    kind: str,
    category: str,
    title: str,
    valid_through: Any = None,
    structured_facts: dict[str, Any] | None = None,
    sha256: str = "",
) -> str:
    facts: dict[str, str] = {}
    if isinstance(structured_facts, dict):
        for key in sorted(structured_facts):
            if str(key) in _FINGERPRINT_EXCLUDED_FACT_KEYS:
                continue
            value = structured_facts[key]
            if value is None or value == "":
                continue
            if isinstance(value, (str, int, float, bool)):
                normalized = _normalize_fingerprint_scalar(value)
                if normalized:
                    facts[str(key)] = normalized
    payload = {
        "kind": str(kind or ""),
        "category": str(category or ""),
        "title": _normalize_logical_name(title),
        "valid_through": _normalize_valid_through(valid_through),
        "facts": facts,
        "sha256": str(sha256 or "").strip().lower(),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _logical_dedup_key(
    kind: str,
    category: str,
    title: str,
    person_name: str = "",
    *,
    valid_through: Any = "",
    client_name: str = "",
    amount_wan: Any = None,
) -> str | None:
    cat = str(category or "").strip()
    version_parts: list[str] = []
    vt_norm = _normalize_valid_through(valid_through)
    if vt_norm:
        version_parts.append(f"vt={vt_norm}")
    if kind == "performance":
        client_norm = _normalize_logical_name(client_name)
        if client_norm:
            version_parts.append(f"client={client_norm}")
        amount_norm = _normalize_amount_for_key(amount_wan)
        if amount_norm:
            version_parts.append(f"amount={amount_norm}")
    suffix = "|" + "|".join(version_parts) if version_parts else ""
    if cat == "business_license":
        return f"business_license{suffix}"
    if cat == "financial_audit":
        year_match = re.search(r"(20\d{2})", unicodedata.normalize("NFKC", str(title or "")))
        if year_match:
            return f"financial_audit:{year_match.group(1)}年度财务审计报告{suffix}"
    if kind == "qualification":
        stripped_title = _PAREN_QUALIFIER_RE.sub("", unicodedata.normalize("NFKC", str(title or ""))).strip()
        base_title = stripped_title if len(_normalize_logical_name(stripped_title)) >= 3 else str(title or "")
        norm = _normalize_logical_name(base_title)
        changed = True
        while changed:
            changed = False
            for suffix_word in _QUAL_LOGICAL_SUFFIXES:
                if norm.endswith(suffix_word) and len(norm) > len(suffix_word):
                    norm = norm[: -len(suffix_word)]
                    changed = True
        if norm:
            return f"{cat}:{norm}{suffix}"
        return None
    if kind == "performance":
        base_title = _PM_PERF_TAG_RE.sub("", str(title or "")).strip() or str(title or "")
        norm = _normalize_logical_name(base_title)
        for contract_tail in _PERF_GENERIC_CONTRACT_SUFFIXES:
            if norm.endswith(contract_tail) and len(norm) - len(contract_tail) >= 6:
                norm = norm[: -len(contract_tail)]
                break
        if len(norm) >= 4:
            return f"performance_contract:{norm}{suffix}"
        return None
    if kind == "personnel":
        norm = _normalize_logical_name(person_name)
        if len(norm) >= 2:
            return f"personnel:{norm}"
        return None
    return None


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    try:
        if hasattr(row, "get"):
            return row.get(key, default)
        return row[key]
    except Exception:
        return default


def _coerce_facts(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return {}


def _load_existing_library_state(conn: Any) -> dict[str, Any]:
    """Load shared library dedup state (SHA + import + logical-name keys) once per transaction."""
    existing_shas: dict[str, str] = {}
    for r in conn.execute(
        """SELECT DISTINCT a.sha256, v.material_id
             FROM company_material_versions v
             JOIN artifacts a ON a.artifact_id = v.artifact_id
            WHERE v.availability <> 'inactive'"""
    ).fetchall():
        sha = str(_row_get(r, "sha256") or "")
        mid = str(_row_get(r, "material_id") or "")
        if sha and mid:
            existing_shas[sha] = mid
    existing_imports: dict[str, str] = {}
    existing_import_shas: dict[str, str] = {}
    for r in conn.execute(
        "SELECT origin_key, source_sha256, material_id FROM company_snapshot_imports"
    ).fetchall():
        material_id = str(_row_get(r, "material_id") or "")
        origin_key = str(_row_get(r, "origin_key") or "")
        source_sha = str(_row_get(r, "source_sha256") or "")
        if origin_key and material_id:
            existing_imports[origin_key] = material_id
        if source_sha and material_id:
            existing_import_shas[source_sha] = material_id

    existing_logical_keys: dict[str, str] = {}
    try:
        logical_rows = conn.execute(
            """SELECT material_id, category, title, structured_facts, valid_through
                 FROM company_material_versions
                WHERE availability <> 'inactive'"""
        ).fetchall()
    except Exception:
        logical_rows = []
    for r in logical_rows or []:
        try:
            material_id = str(_row_get(r, "material_id") or "")
            if not material_id:
                continue
            category = str(_row_get(r, "category") or "").strip()
            title = str(_row_get(r, "title") or "").strip()
            facts = _coerce_facts(_row_get(r, "structured_facts"))
            row_vt_raw = _row_get(r, "valid_through")
            valid_through = (
                row_vt_raw
                if row_vt_raw not in (None, "")
                else facts.get("valid_through")
            )
            if category == "business_license":
                cert_title = str(facts.get("certificate_name") or title or "").strip()
                key = _logical_dedup_key(
                    "qualification", category, cert_title, valid_through=valid_through
                )
                if key:
                    existing_logical_keys[key] = material_id
            elif category in {"qualification_certificate", "financial_audit"}:
                cert_title = str(facts.get("certificate_name") or title or "").strip()
                key = _logical_dedup_key(
                    "qualification", category, cert_title, valid_through=valid_through
                )
                if key:
                    existing_logical_keys[key] = material_id
            elif category == "performance_contract":
                key = _logical_dedup_key(
                    "performance",
                    category,
                    title,
                    client_name=str(facts.get("client_name") or ""),
                    amount_wan=facts.get("contract_amount_wan"),
                )
                if key:
                    existing_logical_keys[key] = material_id
            elif category == "personnel_social_security":
                person_name = str(facts.get("person_name") or "").strip()
                if not person_name and title:
                    person_name = re.split(r"[（(]", title, maxsplit=1)[0].strip()
                key = _logical_dedup_key("personnel", category, title, person_name)
                if key:
                    existing_logical_keys[key] = material_id
        except Exception:
            continue
    return {
        "existing_shas": existing_shas,
        "existing_imports": existing_imports,
        "existing_import_shas": existing_import_shas,
        "existing_logical_keys": existing_logical_keys,
    }


def _is_recommended(
    kind: str,
    status: str,
    *,
    already_in_library: bool,
    duplicate_in_batch: bool,
    ocr_completed: bool,
    same_logical_in_library: bool = False,
    same_logical_in_batch: bool = False,
) -> bool:
    if already_in_library or duplicate_in_batch:
        return False
    if same_logical_in_library or same_logical_in_batch:
        return False
    s = str(status or "").strip()
    if kind == "qualification":
        base = s in {"pass", "unknown"}
    elif kind == "performance":
        base = s == "preliminary_pass"
    elif kind == "personnel":
        base = s != "fail"
    else:
        base = False
    if base and s == "unknown" and not ocr_completed:
        base = False
    return base


def _slug_group_key(prefix: str, seed_text: str) -> str:
    h = hashlib.sha256(seed_text.encode("utf-8")).hexdigest()[:12]
    return f"harvest-{prefix}-{h}"


def _slice_pdf_pages(
    reader: PdfReader,
    page_nums: list[int],
    *,
    max_pages: int = _MAX_PDF_SLICE_PAGES,
) -> _PdfSliceResult | tuple[None, list[int], bool]:
    """Slice selected 1-based pages into a PDF, returning ``(bytes, actual_pages, truncated)``."""
    total = len(reader.pages)
    valid: list[int] = []
    seen: set[int] = set()
    for p in page_nums or []:
        try:
            page_no = int(p)
        except (TypeError, ValueError):
            continue
        if 1 <= page_no <= total and page_no not in seen:
            seen.add(page_no)
            valid.append(page_no)
    if not valid:
        return None, [], False
    truncated = len(valid) > max_pages
    valid = valid[:max_pages]
    writer = PdfWriter()
    for p in valid:
        writer.add_page(reader.pages[p - 1])
    buf = BytesIO()
    writer.write(buf)
    return _PdfSliceResult(buf.getvalue(), valid, truncated)


def _normalize_single_image(raw: bytes) -> tuple[bytes, str]:
    """Validate a single proof image and return ``(bytes, ext)`` accepted by uploads.detect_type."""
    is_jpeg_magic = raw.startswith(b"\xff\xd8\xff")
    is_png_magic = raw.startswith(b"\x89PNG\r\n\x1a\n")
    try:
        with Image.open(BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
            w, h = im.size
            frames = getattr(im, "n_frames", 1)
            if (
                is_jpeg_magic and fmt == "JPEG"
                and w * h <= _MAX_SINGLE_IMAGE_PIXELS and frames == 1
            ):
                im.verify()
                return raw, "jpg"
            if (
                is_png_magic and fmt == "PNG"
                and w * h <= _MAX_SINGLE_IMAGE_PIXELS and frames == 1
            ):
                im.verify()
                return raw, "png"
    except Exception:
        pass

    with Image.open(BytesIO(raw)) as im:
        try:
            im.seek(0)
        except Exception:
            pass
        if im.mode in {"RGBA", "LA"} or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            rgb = bg
        else:
            rgb = im.convert("RGB")
        w, h = rgb.size
        if w * h > _MAX_CONVERT_IMAGE_PIXELS:
            scale = math.sqrt(_MAX_CONVERT_IMAGE_PIXELS / float(w * h))
            new_w = max(1, int(w * scale))
            new_h = max(1, int(h * scale))
            while new_w * new_h > _MAX_CONVERT_IMAGE_PIXELS:
                new_w = max(1, int(new_w * 0.99))
                new_h = max(1, int(new_h * 0.99))
            rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = BytesIO()
        rgb.save(buf, format="PNG", compress_level=1, optimize=False)
        return buf.getvalue(), "png"


def _bundle_images_to_pdf(
    image_blobs: list[bytes],
    *,
    max_pages: int = _MAX_BUNDLE_IMAGES,
) -> tuple[bytes | None, int, bool]:
    """Bundle up to ``max_pages`` images into a multi-page PDF, returning ``(bytes, page_count, truncated)``."""
    blobs = [b for b in (image_blobs or []) if b]
    if not blobs:
        return None, 0, False
    truncated = len(blobs) > max_pages
    selected = blobs[:max_pages]
    pages: list[Image.Image] = []
    for raw in selected:
        try:
            with Image.open(BytesIO(raw)) as im:
                try:
                    im.seek(0)
                except Exception:
                    pass
                if im.mode in {"RGBA", "LA"} or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.getchannel("A"))
                    rgb = bg
                else:
                    rgb = im.convert("RGB")
                w, h = rgb.size
                long_edge = max(w, h)
                if long_edge > _BUNDLE_MAX_EDGE:
                    scale = _BUNDLE_MAX_EDGE / float(long_edge)
                    rgb = rgb.resize(
                        (max(1, int(w * scale)), max(1, int(h * scale))),
                        Image.Resampling.LANCZOS,
                    )
                pages.append(rgb)
        except Exception:
            continue
    if not pages:
        return None, 0, truncated
    buf = BytesIO()
    pages[0].save(
        buf,
        format="PDF",
        save_all=True,
        append_images=pages[1:],
        resolution=150.0,
    )
    pdf_bytes = re.sub(
        rb"/(CreationDate|ModDate) \(D:\d{14}Z\)",
        rb"/\1 (D:20000101000000Z)",
        buf.getvalue(),
    )
    return pdf_bytes, len(pages), truncated


def _is_toc_or_roster_page(text: str) -> bool:
    t = text or ""
    if not t.strip():
        return True
    if _ROSTER_PAGE_RE.search(t):
        return True
    if len(_TOC_DOT_LEADER_RE.findall(t)) >= 3:
        return True
    return False


def _find_personnel_pdf_pages(
    reader: PdfReader,
    name: str,
    *,
    max_pages: int = _MAX_NATIVE_PERSONNEL_PAGES,
    page_texts: list[str] | None = None,
) -> list[int]:
    """Lightweight native-text lookup when historical records lack personnel page numbers."""
    nm = str(name or "").strip()
    if len(nm) < 2:
        return []
    found: list[int] = []
    if page_texts is not None:
        for idx, text in enumerate(page_texts, 1):
            if len(found) >= max_pages:
                break
            if not text.strip() or nm not in text:
                continue
            if not _PERSONNEL_PAGE_KW_RE.search(text):
                continue
            if _is_toc_or_roster_page(text):
                continue
            found.append(idx)
        return found
    for idx, page in enumerate(reader.pages, 1):
        if len(found) >= max_pages:
            break
        try:
            text = page.extract_text() or ""
        except Exception:
            continue
        if not text.strip() or nm not in text:
            continue
        if not _PERSONNEL_PAGE_KW_RE.search(text):
            continue
        if _is_toc_or_roster_page(text):
            continue
        found.append(idx)
    return found


def _personnel_locations(ps: dict[str, Any]) -> list[str]:
    raw = ps.get("proof_locations")
    locs: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            s = str(item or "").strip()
            if s and s not in locs:
                locs.append(s)
    if not locs:
        loc = str(ps.get("location") or "").strip()
        if loc:
            locs.append(loc)
    return locs


def _map_qual_category(doc_label: str) -> str:
    lbl = doc_label or ""
    if "营业执照" in lbl:
        return "business_license"
    if any(k in lbl for k in ("审计报告", "财务报告", "财务报表")):
        return "financial_audit"
    return "qualification_certificate"


def _load_audit_for_harvest(db: Database, store: LocalStore, actor_id: str, case_id: str, audit_id: str) -> dict[str, Any]:
    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        case_row = conn.execute(
            "SELECT * FROM standalone_audit_cases WHERE case_id = %s AND NOT archived",
            (case_id,),
        ).fetchone()
        if case_row is None:
            raise NotFound()
        if actor["role"] != "superadmin" and case_row["owner_user_id"] != actor["user_id"]:
            raise NotFound()
        audit_row = conn.execute(
            "SELECT * FROM standalone_bid_audits WHERE case_id = %s AND audit_id = %s",
            (case_id, audit_id),
        ).fetchone()
        if audit_row is None:
            raise NotFound()
        # Collect existing company library SHA-256s (excluding inactive material) + import records.
        library_state = _load_existing_library_state(conn)
        existing_shas = library_state["existing_shas"]
        existing_imports = library_state["existing_imports"]
        existing_import_shas = library_state["existing_import_shas"]
        existing_logical_keys = library_state["existing_logical_keys"]

    audit = dict(audit_row)
    src_path = store.resolve(str(audit["source_storage_key"]))
    if not src_path.is_file():
        raise NotFound()
    orig_name = str(audit.get("original_filename") or "成品标书.pdf")
    with src_path.open("rb") as fh:
        head = fh.read(1024)
    src_key_lower = str(audit.get("source_storage_key") or "").lower()
    source_format = (
        "pdf"
        if orig_name.lower().endswith(".pdf") or src_key_lower.endswith(".pdf") or b"%PDF-" in head
        else "docx"
    )
    refreshed_pdf_path: Path | None = None
    refreshed_key = audit.get("refreshed_pdf_key")
    if refreshed_key:
        try:
            candidate_path = store.resolve(str(refreshed_key))
        except Exception:
            candidate_path = None
        if candidate_path is not None and candidate_path.is_file():
            refreshed_pdf_path = candidate_path
    return {
        "actor_role": actor["role"],
        "case": dict(case_row),
        "audit": audit,
        "src_path": src_path,
        "refreshed_pdf_path": refreshed_pdf_path,
        "source_format": source_format,
        "existing_shas": existing_shas,
        "existing_imports": existing_imports,
        "existing_import_shas": existing_import_shas,
        "existing_logical_keys": existing_logical_keys,
    }


def _build_harvest_candidates(
    ctx: dict[str, Any],
    include_blobs: bool = True,
    *,
    only_harvest_ids: set[str] | None = None,
    shared_batch_shas: dict[str, str] | None = None,
    shared_batch_logical: dict[str, dict[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build harvestable proof items with extracted file bytes, page metadata and SHA-256.

    Returns ``(candidates, skipped_items)``. When ``include_blobs`` is False the raw file
    bytes are released immediately after hashing to keep preview memory bounded.
    """
    audit = ctx["audit"]
    proof = audit.get("proof_audit_json") if isinstance(audit.get("proof_audit_json"), dict) else {}
    source_format = ctx["source_format"]
    src_path: Path = ctx["src_path"]
    refreshed_pdf_path: Path | None = ctx.get("refreshed_pdf_path")
    orig_name = str(audit.get("original_filename") or "成品标书")
    existing_shas: dict[str, str] = ctx["existing_shas"]
    existing_imports: dict[str, str] = ctx["existing_imports"]
    existing_import_shas: dict[str, str] = ctx["existing_import_shas"]
    existing_logical_keys: dict[str, str] = ctx.get("existing_logical_keys") or {}
    case_row = ctx.get("case") if isinstance(ctx.get("case"), dict) else {}
    case_title = str(case_row.get("title") or orig_name or "").strip()
    audit_id = str(audit.get("audit_id") or "")

    ocr_info = proof.get("ocr") if isinstance(proof.get("ocr"), dict) else {}
    ocr_completed = str(ocr_info.get("status") or "") == "completed"

    qualifications = [q for q in (proof.get("qualifications") or []) if isinstance(q, dict)]
    perf_block = proof.get("performance") if isinstance(proof.get("performance"), dict) else {}
    performance_items = [pf for pf in (perf_block.get("items") or []) if isinstance(pf, dict)]
    personnel_items = [ps for ps in (proof.get("personnel") or []) if isinstance(ps, dict)]

    pdf_reader: PdfReader | None = None

    def _get_pdf_reader() -> PdfReader:
        nonlocal pdf_reader
        if pdf_reader is None:
            pdf_reader = PdfReader(str(src_path))
        return pdf_reader

    pdf_page_texts: list[str] | None = None

    def _get_pdf_page_texts() -> list[str]:
        nonlocal pdf_page_texts
        if pdf_page_texts is None:
            reader = _get_pdf_reader()
            texts: list[str] = []
            for page in reader.pages:
                try:
                    texts.append(page.extract_text() or "")
                except Exception:
                    texts.append("")
            pdf_page_texts = texts
        return pdf_page_texts

    docx_cands: list[Any] | None = None
    docx_by_order: dict[int, Any] = {}

    def _get_docx_cands() -> list[Any]:
        nonlocal docx_cands, docx_by_order
        if docx_cands is None:
            raw = src_path.read_bytes()
            docx_cands, _stats = extract_bid_proof_candidates(raw, "docx", max_candidates=260)
            docx_by_order = {c.order_index: c for c in docx_cands}
        return docx_cands

    refreshed_reader: PdfReader | None = None
    refreshed_failed = False

    def _get_refreshed_reader() -> PdfReader | None:
        nonlocal refreshed_reader, refreshed_failed
        if refreshed_pdf_path is None or refreshed_failed:
            return refreshed_reader
        if refreshed_reader is None:
            try:
                refreshed_reader = PdfReader(str(refreshed_pdf_path))
            except Exception:
                refreshed_failed = True
                refreshed_reader = None
        return refreshed_reader

    all_exact_docx_indices: set[int] = set()
    if source_format == "docx":
        for q in qualifications:
            all_exact_docx_indices.update(_extract_docx_image_indices(str(q.get("location") or "")))
        for pf in performance_items:
            all_exact_docx_indices.update(_extract_docx_image_indices(list(pf.get("locations") or [])))
        for ps in personnel_items:
            all_exact_docx_indices.update(_extract_docx_image_indices(_personnel_locations(ps)))

    def _extract_blob_for_item(
        locations: list[str] | str,
        keyword_hint: str = "",
        bucket_hint: str = "",
    ) -> tuple[bytes | None, str, list[int], int, bool, str | None]:
        """Return ``(blob, ext, pages, page_count, truncated, skip_reason)``."""
        if source_format == "pdf":
            reader = _get_pdf_reader()
            pages = _extract_page_numbers(locations)
            if pages:
                blob, actual_pages, truncated = _slice_pdf_pages(
                    reader, pages, max_pages=_MAX_PDF_SLICE_PAGES
                )
                if blob is not None:
                    return blob, "pdf", actual_pages, len(actual_pages), truncated, None
                return None, "pdf", [], 0, False, "审核记录标注的页码超出标书原件页数范围，无法定位对应页面"
            if bucket_hint == "personnel" and str(keyword_hint or "").strip():
                found = _find_personnel_pdf_pages(
                    reader,
                    str(keyword_hint).strip(),
                    page_texts=_get_pdf_page_texts(),
                )
                if found:
                    blob, actual_pages, truncated = _slice_pdf_pages(
                        reader, found, max_pages=_MAX_PDF_SLICE_PAGES
                    )
                    if blob is not None:
                        return blob, "pdf", actual_pages, len(actual_pages), truncated, None
                return (
                    None,
                    "pdf",
                    [],
                    0,
                    False,
                    "当前历史审核记录未保存该人员的扫描证明页码，重新审标后可自动提取",
                )
            return None, "pdf", [], 0, False, "审核记录未标明证明原件页码，无法定位对应页面"

        # DOCX mode
        indices = _extract_docx_image_indices(locations)
        if indices:
            _get_docx_cands()
            matched = [docx_by_order[i] for i in indices if i in docx_by_order]
            if len(matched) == 1:
                try:
                    blob, ext = _normalize_single_image(matched[0].image_bytes)
                    return blob, ext, [], 1, False, None
                except Exception:
                    return None, "png", [], 0, False, "审核记录定位到的证明图片无法解析，未能沉淀"
            if len(matched) >= 2:
                pdf_bytes, page_count, truncated = _bundle_images_to_pdf(
                    [m.image_bytes for m in matched], max_pages=_MAX_BUNDLE_IMAGES
                )
                if pdf_bytes is not None:
                    return pdf_bytes, "pdf", [], page_count, truncated, None
                return None, "pdf", [], 0, False, "审核记录定位到的多张证明图片无法合并为 PDF，未能沉淀"
        else:
            pages = _extract_page_numbers(locations)
            if pages and refreshed_pdf_path is not None:
                reader = _get_refreshed_reader()
                if reader is not None:
                    blob, actual_pages, truncated = _slice_pdf_pages(
                        reader, pages, max_pages=_MAX_PDF_SLICE_PAGES
                    )
                    if blob is not None:
                        return blob, "pdf", actual_pages, len(actual_pages), truncated, None

        # Fallback for legacy DOCX records that never wrote proof_locations: only when
        # the keyword clearly matches the same bucket and the image is not claimed by
        # another item's exact figure number. Never fall back to an arbitrary bucket image.
        kw = str(keyword_hint or "").strip()
        usable_kw = bool(kw) and (
            (bucket_hint == "personnel" and len(kw) >= 2) or len(kw) >= 6
        )
        if usable_kw:
            cands = _get_docx_cands()
            reserved = all_exact_docx_indices - set(indices)
            hits = []
            for cand in cands:
                if bucket_hint and cand.bucket != bucket_hint:
                    continue
                if cand.order_index in reserved:
                    continue
                if kw in f"{cand.chapter} {cand.nearby_text}":
                    hits.append(cand)
            hits.sort(key=lambda c: c.order_index)
            if len(hits) == 1:
                try:
                    blob, ext = _normalize_single_image(hits[0].image_bytes)
                    return blob, ext, [], 1, False, None
                except Exception:
                    return None, "png", [], 0, False, "匹配到的证明图片无法解析，未能沉淀"
            if len(hits) >= 2:
                pdf_bytes, page_count, truncated = _bundle_images_to_pdf(
                    [h.image_bytes for h in hits], max_pages=_MAX_BUNDLE_IMAGES
                )
                if pdf_bytes is not None:
                    return pdf_bytes, "pdf", [], page_count, truncated, None

        if indices:
            return None, "png", [], 0, False, "未在标书原件中定位到审核记录标注的证明图号"
        return None, "png", [], 0, False, "未在审核记录或标书原件中定位到对应证明原件"

    candidates: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    batch_seen_shas: dict[str, str] = (
        shared_batch_shas if shared_batch_shas is not None else {}
    )
    batch_logical: dict[str, dict[str, str]] | None = shared_batch_logical

    def _register_media(
        *,
        harvest_id: str,
        kind: str,
        title: str,
        loc_text: str,
        blob: bytes,
        ext: str,
        pages: list[int],
        page_count: int,
        truncated: bool,
        filename_stem: str,
        base: dict[str, Any],
    ) -> dict[str, Any]:
        sha = hashlib.sha256(blob).hexdigest()
        import_key = _import_key_for_sha(sha)
        existing_mid = (
            existing_shas.get(sha)
            or existing_imports.get(import_key)
            or existing_import_shas.get(sha)
        )
        duplicate_of = batch_seen_shas.get(sha)
        duplicate_in_batch = duplicate_of is not None
        if duplicate_of is None:
            batch_seen_shas[sha] = harvest_id
        already = bool(existing_mid)

        facts_for_key = base.get("structured_facts") if isinstance(base.get("structured_facts"), dict) else {}
        logical_key = _logical_dedup_key(
            kind,
            str(base["category"]),
            title,
            person_name=str(facts_for_key.get("person_name") or ""),
            valid_through=base.get("valid_through"),
            client_name=str(facts_for_key.get("client_name") or ""),
            amount_wan=facts_for_key.get("contract_amount_wan"),
        )
        same_logical_in_library = bool(
            logical_key and not already and existing_logical_keys.get(logical_key)
        )
        prior_logical: dict[str, str] | None = None
        if batch_logical is not None and logical_key:
            prior_logical = batch_logical.get(logical_key)
        same_logical_in_batch = bool(
            prior_logical is not None and not duplicate_in_batch
        )
        if batch_logical is not None and logical_key and prior_logical is None:
            batch_logical[logical_key] = {
                "harvest_id": harvest_id,
                "audit_id": audit_id,
                "case_title": case_title,
            }
        notes: list[str] = []
        if same_logical_in_library:
            notes.append("公司档案库已有同名资料，请确认是否为新版原件")
        if same_logical_in_batch:
            prior_title = str((prior_logical or {}).get("case_title") or "").strip()
            if prior_title:
                notes.append(f"与较新标书《{prior_title}》为同类原件，默认不勾选")
            else:
                notes.append("与较新标书为同类原件，默认不勾选")
        same_logical_note = "；".join(notes)

        status_str = str(base.get("audit_status") or "")
        recommended = _is_recommended(
            kind,
            status_str,
            already_in_library=already,
            duplicate_in_batch=duplicate_in_batch,
            ocr_completed=ocr_completed,
            same_logical_in_library=same_logical_in_library,
            same_logical_in_batch=same_logical_in_batch,
        )
        content_fingerprint = _content_fingerprint(
            kind=kind,
            category=str(base["category"]),
            title=title,
            valid_through=base.get("valid_through"),
            structured_facts=facts_for_key,
            sha256=sha,
        )
        item: dict[str, Any] = {
            "harvest_id": harvest_id,
            "kind": kind,
            "category": base["category"],
            "title": title[:180],
            "group_key": base["group_key"],
            "group_title": str(base.get("group_title") or "")[:120],
            "audit_status": status_str,
            "audit_status_label": _status_label(kind, status_str),
            "recommended": recommended,
            "already_in_library": already,
            "existing_material_id": existing_mid,
            "duplicate_in_batch": duplicate_in_batch,
            "duplicate_of_harvest_id": duplicate_of,
            "same_logical_in_library": same_logical_in_library,
            "same_logical_in_batch": same_logical_in_batch,
            "same_logical_note": same_logical_note,
            "valid_through": base.get("valid_through"),
            "pages": list(pages),
            "page_count": int(page_count),
            "truncated": bool(truncated),
            "location": loc_text,
            "summary": base.get("summary") or "",
            "filename": _safe_harvest_filename(filename_stem, ext),
            "format": ext,
            "size_bytes": len(blob),
            "sha256": sha,
            "content_fingerprint": content_fingerprint,
            "import_key": import_key,
            "structured_facts": base.get("structured_facts") or {},
            "tags": list(base.get("tags") or []),
        }
        if include_blobs:
            item["_blob"] = blob
        return item

    # 1. Verified Enterprise Qualifications & Audit Reports
    for idx, q in enumerate(qualifications, 1):
        raw_label = str(q.get("doc_label") or "").strip()
        if not raw_label:
            continue
        harvest_id = f"qual_{idx:02d}"
        if only_harvest_ids is not None and harvest_id not in only_harvest_ids:
            continue
        label = _sanitize_harvest_title(raw_label)
        if _is_junk_harvest_title("qualification", raw_label, label):
            skipped_items.append({
                "harvest_id": harvest_id,
                "kind": "qualification",
                "title": (label or raw_label)[:180],
                "reason": "审核结果中的证照标题包含异常识别标记或过短，已自动过滤避免污染档案库",
            })
            continue
        loc = str(q.get("location") or "")
        blob, ext, pages, page_count, truncated, skip_reason = _extract_blob_for_item(
            loc, keyword_hint=label, bucket_hint="qualification"
        )
        if blob is None:
            skipped_items.append({
                "harvest_id": harvest_id,
                "kind": "qualification",
                "title": label[:180],
                "reason": skip_reason or "未定位到对应证明原件",
            })
            continue
        vt_raw = q.get("valid_through")
        vt_dt = _parse_iso_date(vt_raw) if isinstance(vt_raw, str) and vt_raw != "长期" else None
        status_str = str(q.get("status") or "unknown")
        cat = _map_qual_category(label)
        qual_facts: dict[str, Any] = {
            "certificate_name": _clean_fact_text(label, max_len=160),
            "source_bid_label": _clean_fact_text(orig_name, max_len=120),
        }
        excerpt_clean = _clean_fact_text(q.get("redacted_excerpt"), max_len=180)
        if excerpt_clean:
            qual_facts["remarks"] = excerpt_clean
        if cat == "financial_audit":
            year_match = re.search(r"(20\d{2})", f"{label} {excerpt_clean}")
            if year_match:
                qual_facts["audit_year"] = year_match.group(1)
        item = _register_media(
            harvest_id=harvest_id,
            kind="qualification",
            title=label,
            loc_text=loc,
            blob=blob,
            ext=ext,
            pages=pages,
            page_count=page_count,
            truncated=truncated,
            filename_stem=label,
            base={
                "category": cat,
                "group_key": _slug_group_key("qual", label),
                "group_title": label,
                "audit_status": status_str,
                "valid_through": vt_dt.isoformat() if vt_dt else (vt_raw if vt_raw == "长期" else None),
                "summary": str(q.get("note") or ""),
                "structured_facts": qual_facts,
                "tags": ["审标沉淀", "企业证照"],
            },
        )
        candidates.append(item)
        blob = None  # release preview memory as soon as the next item is processed

    # 2. Verified Performance Contracts
    for idx, pf in enumerate(performance_items, 1):
        raw_title = str(pf.get("title") or "").strip()
        if not raw_title:
            continue
        harvest_id = f"perf_{idx:02d}"
        if only_harvest_ids is not None and harvest_id not in only_harvest_ids:
            continue
        sanitized_title = _sanitize_harvest_title(raw_title)
        is_pm_perf = bool(_PM_PERF_TAG_RE.search(sanitized_title))
        clean_title = _PM_PERF_TAG_RE.sub("", sanitized_title).strip() or sanitized_title
        if _is_junk_harvest_title("performance", raw_title, clean_title):
            skipped_items.append({
                "harvest_id": harvest_id,
                "kind": "performance",
                "title": (clean_title or raw_title)[:180],
                "reason": "审核结果中的业绩标题包含异常识别标记或过短，已自动过滤避免污染档案库",
            })
            continue
        locs = list(pf.get("locations") or [])
        blob, ext, pages, page_count, truncated, skip_reason = _extract_blob_for_item(
            locs, keyword_hint=clean_title, bucket_hint="performance"
        )
        if blob is None:
            skipped_items.append({
                "harvest_id": harvest_id,
                "kind": "performance",
                "title": clean_title[:180],
                "reason": skip_reason or "未定位到对应业绩合同原件",
            })
            continue
        verdict = str(pf.get("verdict") or "needs_review")
        eff_dt = str(pf.get("effective_date") or "")
        signed_year = eff_dt[:4] if re.fullmatch(r"20\d{2}.*", eff_dt) else None
        proof_types = set(pf.get("proof_types") or [])
        proof_labels_text = " ".join(
            str(x or "") for x in [*locs, *(pf.get("proof_labels") or ())]
        )
        facts: dict[str, Any] = {
            "source_bid_label": _clean_fact_text(orig_name, max_len=120),
            "has_invoice": "invoice" in proof_types,
            "has_award_notice": "award_notice" in proof_types,
            "has_acceptance": "acceptance" in proof_types,
        }
        if "contract_stamp" in proof_types or any(k in proof_labels_text for k in ("签署", "签章", "盖章")):
            facts["has_contract_stamp"] = True
        if pf.get("client"):
            client_clean = _clean_fact_text(pf["client"], max_len=160)
            if client_clean:
                facts["client_name"] = client_clean
        amount_wan = _safe_float_value(pf.get("effective_amount_wan"))
        if amount_wan is not None:
            facts["contract_amount_wan"] = amount_wan
        if signed_year:
            facts["signed_year"] = signed_year
        scope_clean = _clean_fact_text(pf.get("service_scope") or pf.get("scope_reason"), max_len=180)
        if scope_clean:
            facts["service_scope"] = scope_clean
        summary_parts = []
        if pf.get("client"):
            summary_parts.append(f"甲方：{pf['client']}")
        if amount_wan is not None:
            summary_parts.append(f"金额：{amount_wan}万")
        if eff_dt:
            summary_parts.append(f"日期：{eff_dt}")
        perf_tags = ["审标沉淀", "业绩合同"]
        if is_pm_perf:
            perf_tags.append("项目经理业绩")
        item = _register_media(
            harvest_id=harvest_id,
            kind="performance",
            title=clean_title,
            loc_text=" / ".join(str(x) for x in locs[:3]),
            blob=blob,
            ext=ext,
            pages=pages,
            page_count=page_count,
            truncated=truncated,
            filename_stem=clean_title,
            base={
                "category": "performance_contract",
                "group_key": _slug_group_key("perf", clean_title),
                "group_title": clean_title,
                "audit_status": verdict,
                "valid_through": None,
                "summary": " · ".join(summary_parts) or "业绩证明原件",
                "structured_facts": facts,
                "tags": perf_tags,
            },
        )
        candidates.append(item)
        blob = None

    # 3. Key Personnel Proof Bundles
    for idx, ps in enumerate(personnel_items, 1):
        raw_name = str(ps.get("name") or "").strip()
        role = _sanitize_harvest_title(str(ps.get("role") or "关键人员")) or "关键人员"
        if not raw_name:
            continue
        harvest_id = f"pers_{idx:02d}"
        if only_harvest_ids is not None and harvest_id not in only_harvest_ids:
            continue
        name = _sanitize_harvest_title(raw_name)
        if _is_junk_harvest_title("personnel", raw_name, name):
            skipped_items.append({
                "harvest_id": harvest_id,
                "kind": "personnel",
                "title": (name or raw_name)[:180],
                "reason": "审核结果中的人员姓名包含异常识别标记或过短，已自动过滤避免污染档案库",
            })
            continue
        locs = _personnel_locations(ps)
        display_loc = str(ps.get("location") or "").strip() or " / ".join(locs[:3])
        blob, ext, pages, page_count, truncated, skip_reason = _extract_blob_for_item(
            locs, keyword_hint=name, bucket_hint="personnel"
        )
        if blob is None:
            skipped_items.append({
                "harvest_id": harvest_id,
                "kind": "personnel",
                "title": f"{name}（{role}）"[:180],
                "reason": skip_reason or "未定位到对应人员证明原件",
            })
            continue
        ss_months = list(ps.get("ss_months") or [])
        status_str = str(ps.get("status") or "warning")
        facts_p: dict[str, Any] = {
            "person_name": _clean_fact_text(name, max_len=60),
            "role_title": _clean_fact_text(role, max_len=80),
            "has_social_security": bool(ss_months),
            "source_bid_label": _clean_fact_text(orig_name, max_len=120),
        }
        if ss_months:
            facts_p["social_security_period"] = _clean_fact_text(
                f"{ss_months[0]}～{ss_months[-1]}" if len(ss_months) > 1 else ss_months[0],
                max_len=80,
            )
        extra_pers = _extract_personnel_facts_from_audit(ps, name, locs)
        facts_p.update(extra_pers)
        label = f"{name}（{role}）证书与社保资料"
        item = _register_media(
            harvest_id=harvest_id,
            kind="personnel",
            title=label,
            loc_text=display_loc,
            blob=blob,
            ext=ext,
            pages=pages,
            page_count=page_count,
            truncated=truncated,
            filename_stem=label,
            base={
                "category": "personnel_social_security",
                "group_key": _slug_group_key("pers", name),
                "group_title": f"{name}（{role}）",
                "audit_status": status_str,
                "valid_through": None,
                "summary": f"证书 {ps.get('matched_cert_count', 0)} 项 · 社保 {len(ss_months)} 个月",
                "structured_facts": facts_p,
                "tags": ["审标沉淀", "人员资料", role[:30]],
            },
        )
        candidates.append(item)
        blob = None

    return candidates, skipped_items


def preview_audit_harvest(
    db: Database,
    store: LocalStore,
    actor_id: str,
    case_id: str,
    audit_id: str,
) -> dict[str, Any]:
    ctx = _load_audit_for_harvest(db, store, actor_id, case_id, audit_id)
    cands, skipped_items = _build_harvest_candidates(ctx, include_blobs=False)
    public_items = [{k: c.get(k) for k in _PUBLIC_ITEM_FIELDS} for c in cands]
    return {
        "case_id": case_id,
        "audit_id": audit_id,
        "source_filename": ctx["audit"].get("original_filename") or "",
        "actor_role": ctx["actor_role"],
        "target_status": "pending_review",
        "total_count": len(public_items),
        "new_count": sum(
            1 for c in cands if not c["already_in_library"] and not c["duplicate_in_batch"]
        ),
        "recommended_count": sum(1 for c in cands if c["recommended"]),
        "already_in_library_count": sum(1 for c in cands if c["already_in_library"]),
        "duplicate_in_batch_count": sum(1 for c in cands if c["duplicate_in_batch"]),
        "skipped_count": len(skipped_items),
        "skipped_items": skipped_items,
        "items": public_items,
    }


def commit_audit_harvest(
    db: Database,
    library: Library,
    actor_id: str,
    case_id: str,
    audit_id: str,
    *,
    harvest_ids: list[str] | None = None,
) -> dict[str, Any]:
    ctx = _load_audit_for_harvest(db, library.store, actor_id, case_id, audit_id)
    wanted = set(harvest_ids) if harvest_ids is not None else None
    cands, _skipped_items = _build_harvest_candidates(
        ctx,
        include_blobs=True,
        only_harvest_ids=wanted,
    )
    target_status = "pending_review"
    orig_name = str(ctx["audit"].get("original_filename") or "成品标书")

    created: list[dict[str, Any]] = []
    skipped_dup: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    committed_shas: dict[str, str] = {}

    for c in cands:
        if wanted is not None:
            if c["harvest_id"] not in wanted:
                continue
        elif not c["recommended"]:
            continue

        sha = c["sha256"]
        if c["already_in_library"]:
            skipped_dup.append({
                "harvest_id": c["harvest_id"],
                "title": c["title"],
                "material_id": c["existing_material_id"],
                "reason": "公司档案库已存在相同原件（SHA-256 去重）",
            })
            continue
        if c.get("duplicate_in_batch") or sha in committed_shas:
            skipped_dup.append({
                "harvest_id": c["harvest_id"],
                "title": c["title"],
                "material_id": committed_shas.get(sha) or c.get("existing_material_id"),
                "reason": "与本批其他项为同一原件，已自动去重",
            })
            continue

        blob: bytes | None = c.get("_blob")
        if not blob:
            errors.append({
                "harvest_id": c["harvest_id"],
                "title": c["title"],
                "error": "未取得可入库的证明原件",
            })
            continue

        tmp_path: Path | None = None
        try:
            library.temporary_root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=library.temporary_root,
                prefix="harvest-",
                suffix=f".{c['format']}",
                delete=False,
            ) as tf:
                tf.write(blob)
                tmp_path = Path(tf.name)
            incoming = IncomingFile(
                temporary=tmp_path,
                filename=c["filename"],
                sha256=sha,
                size_bytes=len(blob),
            )
            vt_dt = _parse_iso_date(c["valid_through"]) if isinstance(c.get("valid_through"), str) else None
            loc_note = _CONTROL_CHARS_RE.sub(" ", str(c.get("location") or "标书原件")).strip() or "标书原件"
            source_note = (
                f"由成品标书审核一键逆向沉淀（来源：《{orig_name[:80]}》，{loc_note[:200]}）"
            )[:600]
            values = MaterialWrite(
                name=c["title"],
                category=c["category"],
                tags=c["tags"],
                status=target_status,
                valid_through=vt_dt,
                group_key=c["group_key"],
                group_title=c["group_title"],
                structured_facts=c["structured_facts"],
                source_note=source_note,
            )
            view, is_new = library.add_material(
                actor_id,
                incoming,
                values,
                source_metadata={
                    "basis": "standalone_audit_harvest",
                    "case_id": case_id,
                    "audit_id": audit_id,
                    "source_filename": orig_name,
                    "pages": c["pages"],
                    "note": values.source_note,
                },
                import_key=c["import_key"],
                source_channel="audit_harvest",
                allow_member_pending=True,
            )
            if is_new:
                material_id = view["material_id"]
                committed_shas[sha] = material_id
                created.append({
                    "harvest_id": c["harvest_id"],
                    "title": c["title"],
                    "category": c["category"],
                    "material_id": material_id,
                    "status": view["status"],
                })
            else:
                skipped_dup.append({
                    "harvest_id": c["harvest_id"],
                    "title": c["title"],
                    "material_id": view["material_id"],
                    "reason": "公司档案库已存在相同原件（自动去重）",
                })
        except LibraryProblem as exc:
            errors.append({
                "harvest_id": c["harvest_id"],
                "title": c["title"],
                "error": exc.message,
            })
        except Exception:
            logger.exception("Audit harvest commit failed for candidate %s", c["harvest_id"])
            errors.append({
                "harvest_id": c["harvest_id"],
                "title": c["title"],
                "error": "入库保存失败，请核对原件格式后重试",
            })
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    return {
        "case_id": case_id,
        "audit_id": audit_id,
        "created_count": len(created),
        "dedup_skipped_count": len(skipped_dup),
        "error_count": len(errors),
        "target_status": target_status,
        "created": created,
        "dedup_skipped": skipped_dup,
        "errors": errors,
    }


def _parse_sort_timestamp(value: Any) -> float:
    if isinstance(value, datetime):
        try:
            return value.timestamp()
        except Exception:
            return 0.0
    if isinstance(value, date):
        try:
            return datetime(value.year, value.month, value.day).timestamp()
        except Exception:
            return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0
    return 0.0


def _build_harvest_ctx(
    store: LocalStore,
    *,
    actor_role: str,
    case_row: dict[str, Any],
    audit_row: dict[str, Any],
    library_state: dict[str, Any],
) -> dict[str, Any]:
    audit = dict(audit_row)
    src_path = store.resolve(str(audit["source_storage_key"]))
    if not src_path.is_file():
        raise FileNotFoundError("source file missing")
    orig_name = str(audit.get("original_filename") or "成品标书.pdf")
    with src_path.open("rb") as fh:
        head = fh.read(1024)
    src_key_lower = str(audit.get("source_storage_key") or "").lower()
    source_format = (
        "pdf"
        if orig_name.lower().endswith(".pdf") or src_key_lower.endswith(".pdf") or b"%PDF-" in head
        else "docx"
    )
    refreshed_pdf_path: Path | None = None
    refreshed_key = audit.get("refreshed_pdf_key")
    if refreshed_key:
        try:
            candidate_path = store.resolve(str(refreshed_key))
        except Exception:
            candidate_path = None
        if candidate_path is not None and candidate_path.is_file():
            refreshed_pdf_path = candidate_path
    return {
        "actor_role": actor_role,
        "case": dict(case_row),
        "audit": audit,
        "src_path": src_path,
        "refreshed_pdf_path": refreshed_pdf_path,
        "source_format": source_format,
        "existing_shas": library_state["existing_shas"],
        "existing_imports": library_state["existing_imports"],
        "existing_import_shas": library_state["existing_import_shas"],
        "existing_logical_keys": library_state["existing_logical_keys"],
    }


def preview_audit_harvest_batch(
    db: Database,
    store: LocalStore,
    actor_id: str,
    targets: list[tuple[str, str]],
    *,
    max_cases: int = MAX_BATCH_HARVEST_CASES,
) -> dict[str, Any]:
    normalized: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in targets or []:
        if isinstance(entry, dict):
            case_id = str(entry.get("case_id") or "").strip()
            audit_id = str(entry.get("audit_id") or "").strip()
        else:
            try:
                case_id = str(entry[0] or "").strip()
                audit_id = str(entry[1] or "").strip()
            except Exception:
                continue
        if not case_id or not audit_id:
            continue
        key = (case_id, audit_id)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(key)
    if not normalized:
        raise FinalBidValidationError("请至少选择 1 份标书")
    if len(normalized) > max_cases:
        raise FinalBidValidationError(f"单次批量沉淀最多支持 {max_cases} 份标书，请分批操作")

    summaries_by_index: dict[int, dict[str, Any]] = {
        idx: {
            "case_id": cid,
            "audit_id": aid,
            "case_title": "",
            "source_filename": "",
            "total_count": 0,
            "recommended_count": 0,
            "skipped_count": 0,
            "error": None,
        }
        for idx, (cid, aid) in enumerate(normalized)
    }
    case_errors: list[dict[str, Any]] = []
    valid_entries: list[dict[str, Any]] = []

    with db._transaction() as conn:
        actor = db._actor(conn, actor_id)
        actor_role = str(actor.get("role") or "")
        actor_user_id = str(actor.get("user_id") or "")
        library_state = _load_existing_library_state(conn)
        for idx, (case_id, audit_id) in enumerate(normalized):
            case_row = conn.execute(
                "SELECT * FROM standalone_audit_cases WHERE case_id = %s AND NOT archived",
                (case_id,),
            ).fetchone()
            if case_row is None:
                msg = "未找到对应标书或无权访问"
                summaries_by_index[idx]["error"] = msg
                case_errors.append({
                    "case_id": case_id,
                    "audit_id": audit_id,
                    "case_title": "",
                    "error": msg,
                })
                continue
            case_dict = dict(case_row)
            case_title = str(case_dict.get("title") or "").strip()
            summaries_by_index[idx]["case_title"] = case_title
            owner_id = str(case_dict.get("owner_user_id") or "")
            if actor_role != "superadmin" and owner_id != actor_user_id:
                msg = "未找到对应标书或无权访问"
                summaries_by_index[idx]["error"] = msg
                case_errors.append({
                    "case_id": case_id,
                    "audit_id": audit_id,
                    "case_title": case_title,
                    "error": msg,
                })
                continue
            audit_row = conn.execute(
                "SELECT * FROM standalone_bid_audits WHERE case_id = %s AND audit_id = %s",
                (case_id, audit_id),
            ).fetchone()
            if audit_row is None:
                msg = "未找到对应审标记录"
                summaries_by_index[idx]["error"] = msg
                case_errors.append({
                    "case_id": case_id,
                    "audit_id": audit_id,
                    "case_title": case_title,
                    "error": msg,
                })
                continue
            audit_dict = dict(audit_row)
            summaries_by_index[idx]["source_filename"] = str(
                audit_dict.get("original_filename") or ""
            )
            valid_entries.append({
                "index": idx,
                "case_id": case_id,
                "audit_id": audit_id,
                "case_row": case_dict,
                "audit_row": audit_dict,
            })

    if not valid_entries:
        raise NotFound()

    actor_role = str(actor.get("role") or "")
    # Newest case first so its license/audit report/personnel become the default recommendation.
    valid_entries.sort(
        key=lambda e: (
            _parse_sort_timestamp(e["case_row"].get("updated_at")),
            _parse_sort_timestamp(e["case_row"].get("created_at")),
        ),
        reverse=True,
    )

    shared_shas: dict[str, str] = {}
    shared_logical: dict[str, dict[str, str]] = {}
    all_items: list[dict[str, Any]] = []
    all_skipped: list[dict[str, Any]] = []

    for entry in valid_entries:
        idx = entry["index"]
        case_id = entry["case_id"]
        audit_id = entry["audit_id"]
        case_title = str(entry["case_row"].get("title") or "").strip()
        orig_name = str(entry["audit_row"].get("original_filename") or "成品标书")
        try:
            ctx = _build_harvest_ctx(
                store,
                actor_role=actor_role,
                case_row=entry["case_row"],
                audit_row=entry["audit_row"],
                library_state=library_state,
            )
            cands, skipped_items = _build_harvest_candidates(
                ctx,
                include_blobs=False,
                shared_batch_shas=shared_shas,
                shared_batch_logical=shared_logical,
            )
        except FileNotFoundError:
            msg = "标书原件缺失或无法读取"
            summaries_by_index[idx]["error"] = msg
            case_errors.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "case_title": case_title,
                "error": msg,
            })
            continue
        except Exception:
            logger.exception("Audit harvest batch preview failed for audit %s", audit_id)
            msg = "标书原件解析失败，已跳过该份标书"
            summaries_by_index[idx]["error"] = msg
            case_errors.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "case_title": case_title,
                "error": msg,
            })
            continue

        for c in cands:
            public = {k: c.get(k) for k in _PUBLIC_ITEM_FIELDS}
            public["batch_item_id"] = f"{audit_id}:{c['harvest_id']}"
            public["case_id"] = case_id
            public["audit_id"] = audit_id
            public["case_title"] = case_title
            public["source_filename"] = orig_name
            all_items.append(public)
        for s in skipped_items:
            s_item = dict(s)
            s_item["case_id"] = case_id
            s_item["audit_id"] = audit_id
            s_item["case_title"] = case_title
            all_skipped.append(s_item)

        summaries_by_index[idx].update({
            "case_title": case_title,
            "source_filename": orig_name,
            "total_count": len(cands),
            "recommended_count": sum(1 for c in cands if c["recommended"]),
            "skipped_count": len(skipped_items),
            "error": None,
        })
        # Release per-case reader/candidate references before the next case is processed.
        del ctx, cands, skipped_items

    # Prefer a full multi-page financial audit report over a 1~3 page opinion excerpt within one batch.
    audit_buckets: dict[str, list[dict[str, Any]]] = {}
    for it in all_items:
        if it.get("category") != "financial_audit":
            continue
        if it.get("already_in_library") or it.get("duplicate_in_batch") or it.get("same_logical_in_library"):
            continue
        lkey = _logical_dedup_key(
            "qualification", "financial_audit", str(it.get("title") or ""), valid_through=it.get("valid_through")
        )
        if lkey:
            audit_buckets.setdefault(lkey, []).append(it)
    for bucket in audit_buckets.values():
        if len(bucket) < 2:
            continue
        winner = next((it for it in bucket if not it.get("same_logical_in_batch")), None)
        if winner is None or int(winner.get("page_count") or 0) > 3:
            continue
        fuller = max(bucket, key=lambda x: int(x.get("page_count") or 0))
        if fuller is winner or int(fuller.get("page_count") or 0) < 5:
            continue
        if str(fuller.get("audit_status") or "") not in {"pass", "unknown"}:
            continue
        fuller_pages = int(fuller.get("page_count") or 0)
        winner["same_logical_in_batch"] = True
        winner["recommended"] = False
        winner["same_logical_note"] = f"本批存在更完整原件（{fuller_pages} 页），默认优先推荐完整版"
        fuller["same_logical_in_batch"] = False
        fuller["same_logical_note"] = ""
        fuller["recommended"] = True
        for entry in valid_entries:
            aid = entry["audit_id"]
            if aid in {winner.get("audit_id"), fuller.get("audit_id")}:
                summaries_by_index[entry["index"]]["recommended_count"] = sum(
                    1 for x in all_items if x.get("audit_id") == aid and x.get("recommended")
                )

    cases_summary = [summaries_by_index[i] for i in range(len(normalized))]
    return {
        "target_status": "pending_review",
        "case_count": len(cases_summary),
        "total_count": len(all_items),
        "new_count": sum(
            1 for it in all_items if not it["already_in_library"] and not it["duplicate_in_batch"]
        ),
        "recommended_count": sum(1 for it in all_items if it["recommended"]),
        "already_in_library_count": sum(1 for it in all_items if it["already_in_library"]),
        "duplicate_in_batch_count": sum(1 for it in all_items if it["duplicate_in_batch"]),
        "logical_duplicate_count": sum(
            1 for it in all_items if it["same_logical_in_library"] or it["same_logical_in_batch"]
        ),
        "skipped_count": len(all_skipped),
        "cases": cases_summary,
        "items": all_items,
        "skipped_items": all_skipped,
        "case_errors": case_errors,
    }


def commit_audit_harvest_batch(
    db: Database,
    library: Library,
    actor_id: str,
    selections: list[dict[str, Any]],
    *,
    max_cases: int = MAX_BATCH_HARVEST_CASES,
) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    for entry in selections or []:
        if not isinstance(entry, dict):
            continue
        case_id = str(entry.get("case_id") or "").strip()
        audit_id = str(entry.get("audit_id") or "").strip()
        if not case_id or not audit_id:
            continue
        raw_ids = entry.get("harvest_ids")
        harvest_ids = list(raw_ids) if raw_ids is not None else None
        normalized.append({
            "case_id": case_id,
            "audit_id": audit_id,
            "harvest_ids": harvest_ids,
        })
    if len(normalized) > max_cases:
        raise FinalBidValidationError(f"单次批量沉淀最多支持 {max_cases} 份标书，请分批操作")

    per_case: list[dict[str, Any]] = []
    all_created: list[dict[str, Any]] = []
    all_dedup: list[dict[str, Any]] = []
    all_errors: list[dict[str, Any]] = []

    for sel in normalized:
        case_id = sel["case_id"]
        audit_id = sel["audit_id"]
        harvest_ids = sel["harvest_ids"]
        try:
            res = commit_audit_harvest(
                db,
                library,
                actor_id,
                case_id,
                audit_id,
                harvest_ids=harvest_ids,
            )
        except NotFound:
            msg = "未找到对应标书或审标记录，或无权访问"
            all_errors.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "harvest_id": "",
                "title": "",
                "error": msg,
            })
            per_case.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "created_count": 0,
                "dedup_skipped_count": 0,
                "error_count": 1,
                "target_status": "pending_review",
                "error": msg,
            })
            continue
        except FinalBidValidationError as exc:
            msg = str(exc)
            all_errors.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "harvest_id": "",
                "title": "",
                "error": msg,
            })
            per_case.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "created_count": 0,
                "dedup_skipped_count": 0,
                "error_count": 1,
                "target_status": "pending_review",
                "error": msg,
            })
            continue
        except LibraryProblem as exc:
            msg = exc.message
            all_errors.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "harvest_id": "",
                "title": "",
                "error": msg,
            })
            per_case.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "created_count": 0,
                "dedup_skipped_count": 0,
                "error_count": 1,
                "target_status": "pending_review",
                "error": msg,
            })
            continue
        except Exception:
            logger.exception("Audit harvest batch commit failed for audit %s", audit_id)
            msg = "沉淀入库处理异常，请稍后重试。"
            all_errors.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "harvest_id": "",
                "title": "",
                "error": msg,
            })
            per_case.append({
                "case_id": case_id,
                "audit_id": audit_id,
                "created_count": 0,
                "dedup_skipped_count": 0,
                "error_count": 1,
                "target_status": "pending_review",
                "error": msg,
            })
            continue

        created = [
            {"case_id": case_id, "audit_id": audit_id, **item}
            for item in (res.get("created") or [])
        ]
        dedup = [
            {"case_id": case_id, "audit_id": audit_id, **item}
            for item in (res.get("dedup_skipped") or [])
        ]
        errors = [
            {"case_id": case_id, "audit_id": audit_id, **item}
            for item in (res.get("errors") or [])
        ]
        all_created.extend(created)
        all_dedup.extend(dedup)
        all_errors.extend(errors)
        per_case.append({
            "case_id": case_id,
            "audit_id": audit_id,
            "created_count": len(created),
            "dedup_skipped_count": len(dedup),
            "error_count": len(errors),
            "target_status": str(res.get("target_status") or "pending_review"),
            "error": None,
        })

    return {
        "target_status": "pending_review",
        "case_count": len(per_case),
        "created_count": len(all_created),
        "dedup_skipped_count": len(all_dedup),
        "error_count": len(all_errors),
        "cases": per_case,
        "created": all_created,
        "dedup_skipped": all_dedup,
        "errors": all_errors,
    }
