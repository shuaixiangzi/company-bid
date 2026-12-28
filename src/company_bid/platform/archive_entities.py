"""Normalized SCD Type 2 archive entities, sub-items, lazy PDF preview, OCR cache,
outbox incremental sync, and O(1) lightweight run snapshots (P1 core backbone).
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import unicodedata
from uuid import uuid4

from psycopg.types.json import Jsonb
from psycopg.types.range import Range

from ..archive_fact_verifier import as_truthy_bool
from ..archive_personnel import personnel_fields
from ..personnel_roles import (
    VALID_BINDING_STATUSES,
    VALID_EVIDENCE_SOURCES,
    is_non_technical_signatory_role,
    normalize_personnel_role_category,
    parse_required_role,
)

_LOGGER = logging.getLogger(__name__)

# Bitmask flags for archive_entities.evidence_flags_mask
FLAG_AWARD_NOTICE = 1 << 0
FLAG_CONTRACT_COVER = 1 << 1
FLAG_CONTRACT_SCOPE = 1 << 2
FLAG_CONTRACT_STAMP = 1 << 3
FLAG_ACCEPTANCE = 1 << 4
FLAG_INVOICE = 1 << 5
FLAG_SOCIAL_SECURITY = 1 << 6
FLAG_LABOR_CONTRACT = 1 << 7
FLAG_KEY_PERSONNEL = 1 << 8
FLAG_TITLE_CERT = 1 << 9
FLAG_DEGREE_CERT = 1 << 10
FLAG_CP_CERT = 1 << 11

AUXILIARY_PAGE_ROLES = frozenset({
    "目录页", "技术规范/附件", "通用/专用条款", "空白/无字页",
})


def is_auxiliary_page_role(role: str | None) -> bool:
    return _norm(role) in AUXILIARY_PAGE_ROLES

DEFAULT_PREVIEW_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB LRU cap
DEFAULT_LIGHT_SNAPSHOT_THRESHOLD = 2000

_CONTRACT_CODE_RE = re.compile(
    r"(?:合同编号|编号|合同号|协议编号)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9\-_/\.]{3,63})",
    re.I,
)
_SS_PERIOD_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*[-./年]\s*(1[0-2]|0?[1-9])\s*月?"
    r"(?:\s*(?:至|到|~|～|[-—–])\s*((?:19|20)\d{2})\s*[-./年]\s*(1[0-2]|0?[1-9])\s*月?)?(?!\d)"
)
_DISCIPLINE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("阴极保护", ("阴极保护", "阴保", "牺牲阳极", "外加电流", "恒电位仪", "深井阳极", "排流", "测试桩")),
    ("管道检测", ("管道检测", "外检测", "内检测", "密间隔电位", "CIPS", "DCVG", "PCM", "防腐层", "杂散电流", "交流干扰")),
    ("防腐施工", ("防腐", "喷砂", "涂装", "补口", "保温", "3PE", "包覆", "衬里", "除锈")),
    ("无损检测", ("无损检测", "RT", "UT", "MT", "PT", "射线", "超声", "磁粉", "渗透", "焊缝")),
    ("在线监测", ("在线监测", "远程监测", "智能测试桩", "物联网", "SCADA", "腐蚀监测", "传感器")),
    ("完整性评价", ("完整性", "风险评估", "适用性评价", "合于使用", "RBI", "FFS", "定量风险")),
    ("储罐场站", ("储罐", "罐底", "油库", "站场", "压缩机站", "LNG", "阀室", "码头", "海管")),
    ("电力电气", ("电气", "变电", "接地", "变压器", "光伏", "风电", "高压", "配电")),
    ("工程监理", ("监理", "造价", "咨询", "设计", "勘察")),
)

_SUB_TYPE_LABELS_ZH = {
    "business_license": "营业执照",
    "bank_account_permit": "开户许可/基本户",
    "bank_credit": "银行资信/授信",
    "tax_certificate": "税务/纳税信用",
    "iso_system": "管理体系认证",
    "safety_license": "安全生产许可",
    "construction_qualification": "工程施工/承包资质",
    "cp_qualification": "防腐蚀/阴保专业资质",
    "inspection_qualification": "检验检测资质(CMA/CNAS)",
    "other_qualification": "其他资质证书",
    "comprehensive_contract": "综合合同",
    "framework_contract": "框架/年度协议",
    "single_contract": "单项业绩合同",
    "personnel_profile": "人员资质档",
    "financial_audit_report": "财务审计报告",
    "technical_scheme": "技术方案/参考素材",
    "general_archive": "其他综合资料",
}

_PREVIEW_CACHE_WRITE_COUNT = 0


def entity_id_for(category: str, group_key: str | None, material_id: str | None = None) -> str:
    """Stable logical entity identity across individual material version bumps."""
    if group_key:
        return f"library-group-{category}-{group_key}"
    if not material_id:
        raise ValueError("material_id is required when group_key is None.")
    return f"library-single-{material_id}"


def sharded_object_relpath(sha256_hex: str, suffix: str, *, bucket: str = "archive") -> str:
    """Return a two-level hash-sharded relative path under library-objects/."""
    clean = str(sha256_hex).lower()
    if len(clean) < 4:
        raise ValueError("Invalid sha256 digest for sharded path.")
    ext = suffix if suffix.startswith(".") or not suffix else f".{suffix}"
    if bucket == "archive":
        return f"library-objects/{clean[:2]}/{clean[2:4]}/{clean}{ext}"
    return f"library-objects/{bucket}/{clean[:2]}/{clean[2:4]}/{clean}{ext}"


def async_index_enabled() -> bool:
    return os.environ.get("COMPANY_BID_ASYNC_ARCHIVE_INDEX", "").strip().lower() in {"1", "true", "yes", "on"}


def light_snapshot_threshold() -> int:
    raw = os.environ.get("COMPANY_BID_LIGHT_SNAPSHOT_THRESHOLD", "").strip()
    if raw.isdigit():
        return max(0, int(raw))
    return DEFAULT_LIGHT_SNAPSHOT_THRESHOLD


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _to_decimal_wan(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return dec.quantize(Decimal("0.000001"))


def _to_year(value: object) -> int | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    raw = str(value).strip()
    if re.fullmatch(r"(?:19|20)\d{2}|2100", raw):
        yr = int(raw)
        return yr if 1950 <= yr <= 2100 else None
    return None


def _parse_iso_date(value: object) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return None
    return None


def parse_ss_daterange(period: str | None) -> tuple[Range[date], str] | None:
    """Parse '2025-09至2026-03' or '2026-03' into half-open PostgreSQL daterange [start, end_excl)."""
    raw = _norm(period)
    if not raw:
        return None
    m = _SS_PERIOD_RE.search(raw)
    if not m:
        return None
    y1, m1 = int(m.group(1)), int(m.group(2))
    y2 = int(m.group(3)) if m.group(3) else y1
    m2 = int(m.group(4)) if m.group(4) else m1
    if (y2, m2) < (y1, m1):
        y1, m1, y2, m2 = y2, m2, y1, m1
    start = date(y1, m1, 1)
    last_day = calendar.monthrange(y2, m2)[1]
    end_excl = date(y2, m2, last_day) + timedelta(days=1)
    label = f"{y1:04d}-{m1:02d}" if (y1, m1) == (y2, m2) else f"{y1:04d}-{m1:02d}至{y2:04d}-{m2:02d}"
    return Range(start, end_excl, "[)"), label


def infer_sub_type(
    category: str,
    title: str,
    facts: dict,
    page_roles: list[str],
    filename: str = "",
    sub_item_count: int = 0,
) -> str:
    """Classify finer archive sub_type (e.g. separating bank/tax permits from core qualifications)."""
    blob = _norm(" ".join([
        title,
        filename,
        " ".join(page_roles),
        str(facts.get("certificate_name") or ""),
        str(facts.get("service_scope") or ""),
        str(facts.get("remarks") or ""),
    ]))
    if category == "business_license":
        return "business_license"
    if category == "qualification_certificate":
        if any(k in blob for k in ("开户许可", "基本存款账户", "银行开户", "开户银行")):
            return "bank_account_permit"
        if any(k in blob for k in ("资信证明", "银行信用", "授信", "AAA", "信用等级")):
            return "bank_credit"
        if any(k in blob for k in ("纳税信用", "完税证明", "税务登记", "无欠税")):
            return "tax_certificate"
        if any(k in blob for k in ("安全生产许可", "安许证")):
            return "safety_license"
        if any(k in blob.upper() for k in ("ISO", "GB/T19001", "GB/T24001", "GB/T45001", "QHSE", "HSE", "管理体系")):
            return "iso_system"
        if any(k in blob.upper() for k in ("CMA", "CNAS", "检验检测", "特种设备检验")):
            return "inspection_qualification"
        if any(k in blob for k in ("防腐蚀", "阴极保护", "阴保")):
            return "cp_qualification"
        if any(k in blob for k in ("施工总承包", "专业承包", "建筑业企业", "承装", "压力管道")):
            return "construction_qualification"
        return "other_qualification"
    if category == "performance_contract":
        if sub_item_count >= 2 or any(k in blob for k in ("综合", "一揽子", "打包", "多专业", "EPC")):
            return "comprehensive_contract"
        if any(k in blob for k in ("框架", "年度协议", "入围", "单价合同")):
            return "framework_contract"
        return "single_contract"
    if category == "personnel_social_security":
        return "personnel_profile"
    if category == "financial_audit":
        return "financial_audit_report"
    if category == "technical_reference":
        return "technical_scheme"
    return "general_archive"


def extract_discipline_tags(text_blob: str, explicit_tags: list[str] | None = None) -> list[str]:
    norm_blob = _norm(text_blob)
    upper_blob = norm_blob.upper()
    out: list[str] = []
    for tag in explicit_tags or ():
        clean = _norm(tag)
        if clean and clean not in out:
            out.append(clean)
    for label, keywords in _DISCIPLINE_KEYWORDS:
        if label in out:
            continue
        for kw in keywords:
            if (kw.isascii() and kw.upper() in upper_blob) or (not kw.isascii() and kw in norm_blob):
                out.append(label)
                break
    return out[:24]


def compute_evidence_flags_mask(category: str, page_roles: list[str], facts: dict) -> int:
    roles_blob = "、".join(_norm(r) for r in page_roles if r)
    mask = 0
    if as_truthy_bool(facts.get("has_award_notice")) or "中标通知" in roles_blob or "成交通知" in roles_blob:
        mask |= FLAG_AWARD_NOTICE
    if "合同首页" in roles_blob or "封面" in roles_blob:
        mask |= FLAG_CONTRACT_COVER
    if "合同范围" in roles_blob or "服务内容" in roles_blob or "明细" in roles_blob:
        mask |= FLAG_CONTRACT_SCOPE
    if as_truthy_bool(facts.get("has_contract_stamp")) or "签章" in roles_blob or "盖章" in roles_blob:
        mask |= FLAG_CONTRACT_STAMP
    if as_truthy_bool(facts.get("has_acceptance")) or "验收" in roles_blob or "竣工" in roles_blob or "完工" in roles_blob:
        mask |= FLAG_ACCEPTANCE
    if as_truthy_bool(facts.get("has_invoice")) or "发票" in roles_blob:
        mask |= FLAG_INVOICE
    if as_truthy_bool(facts.get("has_social_security")) or "社保" in roles_blob or "参保" in roles_blob:
        mask |= FLAG_SOCIAL_SECURITY
    if as_truthy_bool(facts.get("has_labor_contract")) or "劳动合同" in roles_blob:
        mask |= FLAG_LABOR_CONTRACT
    if "关键人员" in roles_blob or "项目经理" in roles_blob:
        mask |= FLAG_KEY_PERSONNEL
    if "职称" in roles_blob or facts.get("title_level"):
        mask |= FLAG_TITLE_CERT
    if "学历" in roles_blob or "学位" in roles_blob or "毕业" in roles_blob:
        mask |= FLAG_DEGREE_CERT
    if ("专业认证" in roles_blob or facts.get("cp_level")
            or re.search(r"(?<![A-Za-z0-9])CPL?[1-4](?![A-Za-z0-9])", str(facts.get("certificate_level") or ""), re.I)):
        mask |= FLAG_CP_CERT
    return mask


def compute_missing_flags(category: str, mask: int, facts: dict, valid_through: date | None, *, today: date | None = None) -> list[str]:
    missing: list[str] = []
    ref_day = today or date.today()
    if valid_through is not None and valid_through < ref_day:
        missing.append("expired")
    if category == "performance_contract":
        if not (mask & FLAG_CONTRACT_STAMP):
            missing.append("contract_stamp")
        if not (mask & FLAG_ACCEPTANCE):
            missing.append("acceptance")
        if not (mask & FLAG_INVOICE):
            missing.append("invoice")
        if _to_decimal_wan(facts.get("contract_amount_wan")) is None:
            missing.append("amount_wan")
        if _to_year(facts.get("signed_year")) is None:
            missing.append("signed_year")
        if not _norm(facts.get("client_name")):
            missing.append("client_name")
    elif category == "personnel_social_security":
        if not (mask & FLAG_SOCIAL_SECURITY):
            missing.append("social_security")
        if not (mask & FLAG_LABOR_CONTRACT):
            missing.append("labor_contract")
        if not _norm(facts.get("person_name")):
            missing.append("person_name")
    elif category == "qualification_certificate":
        if valid_through is None:
            missing.append("valid_through")
    return missing


_BARE_HT_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])(HT-\d{2,4}(?:-[A-Za-z]{1,4})?(?:[A-Za-z]{1,3})?-?\d{1,5})(?![A-Za-z0-9])",
    re.I,
)


def _extract_contract_code(facts: dict, title: str) -> str | None:
    for key in ("contract_code", "contract_no", "certificate_no"):
        val = _norm(facts.get(key))
        if val and len(val) <= 80:
            return val
    for text in (facts.get("remarks"), title):
        normed = _norm(text)
        m = _CONTRACT_CODE_RE.search(normed)
        if m:
            return m.group(1).strip()
        m2 = _BARE_HT_CODE_RE.search(normed)
        if m2:
            return m2.group(1).strip().upper()
    return None


def extract_pdf_native_pages(source: Path | bytes, *, max_chars_per_page: int = 8000) -> list[tuple[int, str, int, int]]:
    """Extract (page_no_1based, native_text, width_pt, height_pt) without rasterizing PNGs."""
    try:
        import pypdfium2 as pdfium
    except Exception:
        return []
    pages: list[tuple[int, str, int, int]] = []
    try:
        doc_input = str(source) if isinstance(source, Path) else source
        with pdfium.PdfDocument(doc_input) as document:
            for idx in range(len(document)):
                with closing(document[idx]) as page:
                    w, h = page.get_size()
                    with closing(page.get_textpage()) as tp:
                        n_chars = tp.count_chars()
                        text = tp.get_text_range(0, min(n_chars, max_chars_per_page)) if n_chars > 0 else ""
                pages.append((idx + 1, text.strip(), max(1, int(round(w))), max(1, int(round(h)))))
    except Exception as exc:
        _LOGGER.debug("PDF native text extraction skipped (%s).", type(exc).__name__)
        return []
    return pages


def evict_preview_cache_lru(cache_root: Path, max_bytes: int = DEFAULT_PREVIEW_CACHE_MAX_BYTES) -> dict[str, int]:
    """Enforce bounded LRU disk quota on lazy-rendered WebP/JPEG preview cache."""
    if not cache_root.is_dir() or max_bytes <= 0:
        return {"removed_files": 0, "freed_bytes": 0, "remaining_bytes": 0}
    entries: list[tuple[float, int, Path]] = []
    total = 0
    for path in cache_root.rglob("*"):
        if not path.is_file() or path.name.startswith(".tmp-"):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        total += st.st_size
        entries.append((st.st_atime or st.st_mtime, st.st_size, path))
    if total <= max_bytes:
        return {"removed_files": 0, "freed_bytes": 0, "remaining_bytes": total}
    entries.sort(key=lambda item: item[0])
    target = int(max_bytes * 0.85)
    removed = 0
    freed = 0
    for _, size, path in entries:
        if total <= target:
            break
        try:
            path.unlink(missing_ok=True)
            total -= size
            freed += size
            removed += 1
        except OSError:
            pass
    return {"removed_files": removed, "freed_bytes": freed, "remaining_bytes": total}


def render_pdf_page_preview(
    store_root: Path,
    pdf_path: Path,
    pdf_sha256: str,
    page_no: int,
    *,
    max_edge: int = 1200,
    prefer_webp: bool = True,
    max_cache_bytes: int | None = None,
) -> tuple[Path, str]:
    """Lazily rasterize one PDF page to WebP (or JPEG fallback) inside bounded LRU preview cache."""
    global _PREVIEW_CACHE_WRITE_COUNT
    import pypdfium2 as pdfium
    from PIL import Image, features

    edge = max(128, min(2400, int(max_edge)))
    use_webp = bool(prefer_webp and features.check("webp"))
    ext = "webp" if use_webp else "jpg"
    media = "image/webp" if use_webp else "image/jpeg"
    cache_root = store_root / "preview-cache"
    target_dir = cache_root / pdf_sha256[:2] / pdf_sha256[2:4]
    target = target_dir / f"{pdf_sha256}_p{page_no:05d}_{edge}.{ext}"
    if target.is_file():
        try:
            if target.stat().st_size > 0:
                os.utime(target, None)
                return target, media
        except OSError:
            pass

    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = target_dir / f".tmp-{uuid4().hex}.{ext}"
    try:
        with pdfium.PdfDocument(str(pdf_path)) as document:
            if not (1 <= page_no <= len(document)):
                raise IndexError(f"PDF page_no {page_no} out of range 1..{len(document)}")
            with closing(document[page_no - 1]) as page:
                w, h = page.get_size()
                scale = max(0.25, min(2.5, edge / max(w, h, 1.0)))
                with closing(page.render(scale=scale)) as raster:
                    with raster.to_pil() as img:
                        rgb = img.convert("RGB") if img.mode not in ("RGB", "L") else img
                        if use_webp:
                            rgb.save(tmp, format="WEBP", quality=78, method=4)
                        else:
                            rgb.save(tmp, format="JPEG", quality=80, optimize=True)
                        if rgb is not img:
                            rgb.close()
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    _PREVIEW_CACHE_WRITE_COUNT += 1
    cap = max_cache_bytes
    if cap is None:
        raw_cap = os.environ.get("COMPANY_BID_PREVIEW_CACHE_MAX_MB", "").strip()
        cap = int(raw_cap) * 1024 * 1024 if raw_cap.isdigit() else DEFAULT_PREVIEW_CACHE_MAX_BYTES
    if max_cache_bytes is not None or _PREVIEW_CACHE_WRITE_COUNT % 50 == 0:
        evict_preview_cache_lru(cache_root, cap)
    return target, media


# ---------------------------------------------------------------------------
# Once-verified OCR PostgreSQL cache
# ---------------------------------------------------------------------------

def record_verified_page_ocr(
    connection,
    *,
    image_sha256: str,
    mode: str,
    engine_fingerprint: str | dict,
    call_id: str,
    request_sha256: str | None,
    response_sha256: str | None,
    text_sha256: str,
    cleaned_text: str,
) -> None:
    """Persist an authenticated OCR transcript once so index sync never re-reads PNGs/SQLite."""
    if isinstance(engine_fingerprint, (dict, list)):
        fp_str = json.dumps(engine_fingerprint, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        fp_str = str(engine_fingerprint or "unknown")
    connection.execute(
        """INSERT INTO archive_page_ocr
           (image_sha256, mode, engine_fingerprint, call_id, request_sha256, response_sha256,
            text_sha256, cleaned_text, char_count, verified_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
           ON CONFLICT (image_sha256) DO UPDATE SET
               mode = EXCLUDED.mode,
               engine_fingerprint = EXCLUDED.engine_fingerprint,
               call_id = EXCLUDED.call_id,
               request_sha256 = EXCLUDED.request_sha256,
               response_sha256 = EXCLUDED.response_sha256,
               text_sha256 = EXCLUDED.text_sha256,
               cleaned_text = EXCLUDED.cleaned_text,
               char_count = EXCLUDED.char_count,
               verified_at = clock_timestamp()
           WHERE (archive_page_ocr.mode NOT IN ('deepseek', 'tender_reuse')
                  OR EXCLUDED.mode IN ('deepseek', 'tender_reuse'))
             AND (archive_page_ocr.text_sha256 <> EXCLUDED.text_sha256
                  OR (archive_page_ocr.mode <> 'deepseek' AND EXCLUDED.mode = 'deepseek'))""",
        (image_sha256, mode, fp_str, str(call_id or "unknown"), request_sha256, response_sha256,
         text_sha256, cleaned_text, len(cleaned_text)),
    )


def cached_page_ocr_texts(
    connection,
    image_sha256s: list[str] | set[str],
    *,
    official_only: bool = True,
    allowed_modes: tuple[str, ...] | None = None,
    intranet_engine_tag: str | None = None,
) -> dict[str, str]:
    """Batch-fetch already-verified OCR transcripts in a single SQL query."""
    shas = sorted({s for s in image_sha256s if s and len(s) == 64})
    if not shas:
        return {}
    req_engine = (intranet_engine_tag or "").strip().lower()
    if allowed_modes is not None:
        modes = [m for m in allowed_modes if m]
        if not modes:
            return {}
        if req_engine and "intranet_paddle" in modes:
            rows = connection.execute(
                """SELECT image_sha256, cleaned_text FROM archive_page_ocr
                    WHERE image_sha256 = ANY(%s)
                      AND mode = ANY(%s)
                      AND (mode <> 'intranet_paddle' OR engine_fingerprint LIKE %s)""",
                (shas, modes, f'%"engine":"{req_engine}"%'),
            ).fetchall()
        else:
            rows = connection.execute(
                """SELECT image_sha256, cleaned_text FROM archive_page_ocr
                    WHERE image_sha256 = ANY(%s) AND mode = ANY(%s)""",
                (shas, modes),
            ).fetchall()
    elif official_only:
        rows = connection.execute(
            """SELECT image_sha256, cleaned_text FROM archive_page_ocr
                WHERE image_sha256 = ANY(%s) AND mode IN ('deepseek', 'tender_reuse')""",
            (shas,),
        ).fetchall()
    else:
        rows = connection.execute(
            """SELECT image_sha256, cleaned_text FROM archive_page_ocr
                WHERE image_sha256 = ANY(%s)""",
            (shas,),
        ).fetchall()
    return {row["image_sha256"]: row["cleaned_text"] for row in rows}


# ---------------------------------------------------------------------------
# Catalog revision & SCD Type 2 entity synchronization
# ---------------------------------------------------------------------------

def current_catalog_revision(connection) -> int:
    row = connection.execute(
        "SELECT revision FROM company_archive_catalog_version WHERE singleton"
    ).fetchone()
    return int(row["revision"]) if row else 0


def bump_catalog_revision(connection) -> int:
    row = connection.execute(
        "UPDATE company_archive_catalog_version SET revision = revision + 1 WHERE singleton RETURNING revision"
    ).fetchone()
    return int(row["revision"]) if row else 0


def enqueue_entity_outbox(connection, entity_id: str, *, reason: str = "entity_updated", revision: int | None = None) -> None:
    rev = current_catalog_revision(connection) if revision is None else int(revision)
    connection.execute(
        """INSERT INTO archive_index_outbox (entity_id, reason, catalog_revision, status)
           VALUES (%s, %s, %s, 'pending')
           ON CONFLICT (entity_id) WHERE status = 'pending'
           DO UPDATE SET reason = EXCLUDED.reason,
                         catalog_revision = GREATEST(archive_index_outbox.catalog_revision, EXCLUDED.catalog_revision),
                         created_at = clock_timestamp()""",
        (entity_id, reason, rev),
    )


def _merge_entity_rows(
    category: str,
    group_key: str | None,
    rows: list[dict],
    *,
    override_card: dict | None = None,
    ocr_by_sha: dict[str, str] | None = None,
    native_text_by_doc: dict[str, str] | None = None,
    extra_page_roles: list[str] | None = None,
) -> dict:
    """Compute normalized archive_entities payload from latest member material rows."""
    active_rows = [r for r in rows if r["status"] == "active"]
    pending_rows = [r for r in rows if r["status"] == "pending_review"]
    if active_rows:
        status = "active"
        basis_rows = active_rows
    elif pending_rows:
        status = "pending_review"
        basis_rows = pending_rows
    else:
        status = "inactive"
        basis_rows = rows

    basis_rows = sorted(basis_rows, key=lambda r: (r["name"], r["material_id"]))
    first = basis_rows[0]
    eid = entity_id_for(category, group_key, first["material_id"])
    title = "营业执照" if category == "business_license" else _norm(first.get("group_title") or first["name"]) or "待核资料"

    merged_facts: dict = {}
    page_roles: list[str] = [r for r in (extra_page_roles or ()) if _norm(r)]
    tags: list[str] = []
    sub_items: list[dict] = []
    valid_froms: list[date] = []
    valid_throughs: list[date] = []
    ver_statuses: set[str] = set()

    for r in basis_rows:
        sf = r.get("structured_facts") or {}
        for k, v in sf.items():
            if k == "sub_items" and isinstance(v, list):
                sub_items.extend(item for item in v if isinstance(item, dict))
                continue
            if k == "page_role":
                role_val = _norm(v)
                if role_val:
                    page_roles.append(role_val)
                continue
            if v in (None, "", []):
                continue
            if k in ("has_award_notice", "has_acceptance", "has_contract_stamp", "has_invoice",
                     "has_social_security", "has_labor_contract"):
                if as_truthy_bool(v):
                    merged_facts[k] = True
                elif k not in merged_facts:
                    merged_facts[k] = False
            elif k not in merged_facts:
                merged_facts[k] = v
        for t in r.get("tags") or ():
            ct = _norm(t)
            if ct and ct not in tags:
                tags.append(ct)
        if r.get("valid_from"):
            valid_froms.append(r["valid_from"])
        if r.get("valid_through"):
            valid_throughs.append(r["valid_through"])
        sm = r.get("source_metadata") or {}
        vs = sm.get("verification_status")
        if vs in {"scanned_raw", "auto_indexed", "ai_extracted", "human_verified", "pending_review"}:
            ver_statuses.add(vs)
        elif sm.get("basis") == "archive_assistant_intake":
            ver_statuses.add("auto_indexed")
        else:
            ver_statuses.add("pending_review")

    if override_card and isinstance(override_card, dict):
        vs = override_card.get("verification_status")
        if vs in {"scanned_raw", "auto_indexed", "ai_extracted", "human_verified", "pending_review"}:
            verification_status = vs
        elif vs == "unverified":
            verification_status = (
                "ai_extracted" if "ai_extracted" in ver_statuses else
                "auto_indexed" if "auto_indexed" in ver_statuses else
                "scanned_raw" if "scanned_raw" in ver_statuses else
                "pending_review"
            )
        else:
            verification_status = "human_verified"
    elif "human_verified" in ver_statuses:
        verification_status = "human_verified"
    elif "ai_extracted" in ver_statuses:
        verification_status = "ai_extracted"
    elif "auto_indexed" in ver_statuses:
        verification_status = "auto_indexed"
    elif "scanned_raw" in ver_statuses:
        verification_status = "scanned_raw"
    else:
        verification_status = "pending_review"

    p_fields = (
        personnel_fields([r.get("structured_facts") or {} for r in basis_rows], override_card)
        if category == "personnel_social_security"
        else {}
    )
    emp_status = p_fields.get("employment_status") if category == "personnel_social_security" else None
    disp_status = p_fields.get("dispatch_status") if category == "personnel_social_security" else None
    if category == "personnel_social_security":
        for k in ("employment_status", "dispatch_status", "current_project", "available_after"):
            if p_fields.get(k) is not None:
                merged_facts[k] = p_fields[k]

    contract_code = _extract_contract_code(merged_facts, title)
    client_name = _norm(merged_facts.get("client_name")) or None
    sign_year = _to_year(merged_facts.get("signed_year") or merged_facts.get("audit_year"))
    amount_wan = _to_decimal_wan(merged_facts.get("contract_amount_wan"))
    person_name = _norm(merged_facts.get("person_name")) or None
    if not person_name and category == "personnel_social_security":
        candidate = title.split("·", 1)[0].strip()
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", candidate):
            person_name = candidate

    vf = min(valid_froms) if valid_froms else None
    vt = max(valid_throughs) if valid_throughs else None
    mask = compute_evidence_flags_mask(category, page_roles, merged_facts)
    missing = compute_missing_flags(category, mask, merged_facts, vt)
    sub_type = infer_sub_type(
        category, title, merged_facts, page_roles, first.get("filename") or "", sub_item_count=len(sub_items)
    )

    snippets: list[str] = []
    if ocr_by_sha:
        for idx, r in enumerate(basis_rows[:4], 1):
            t = ocr_by_sha.get(r["sha256"])
            if t:
                snippets.append(f"[p{idx}] {t[:200]}")
    if native_text_by_doc:
        for idx, r in enumerate(basis_rows[:4], 1):
            t = native_text_by_doc.get(f"mat-{r['material_id']}")
            if t:
                snippets.append(f"[p{idx}] {t[:200]}")

    summary_parts: list[str] = [title]
    if client_name:
        summary_parts.append(f"业主：{client_name}")
    if sign_year:
        summary_parts.append(f"年份：{sign_year}")
    if amount_wan is not None:
        summary_parts.append(f"金额：{amount_wan.normalize():f}万元")
    if scope := _norm(merged_facts.get("service_scope")):
        summary_parts.append(f"范围：{scope[:160]}")
    if cert := _norm(merged_facts.get("certificate_name")):
        summary_parts.append(f"证书：{cert[:120]}")
    if person_name and category == "personnel_social_security":
        summary_parts.append(f"人员：{person_name}")
    if sub_items:
        joined = "；".join(_norm(it.get("title_or_summary") or it.get("title") or "")[:40] for it in sub_items[:4])
        if joined:
            summary_parts.append(f"分项：{joined}")
    summary_text = " | ".join(p for p in summary_parts if p)[:500]

    discipline_blob = " ".join([
        title,
        str(merged_facts.get("service_scope") or ""),
        str(merged_facts.get("certificate_name") or ""),
        " ".join(str(it.get("title_or_summary") or it.get("discipline_tag") or "") for it in sub_items),
        " ".join(snippets),
    ])
    discipline_tags = extract_discipline_tags(discipline_blob, tags)

    search_parts = [
        title,
        contract_code or "",
        client_name or "",
        person_name or "",
        _norm(merged_facts.get("service_scope")),
        _norm(merged_facts.get("project_overview")),
        _norm(merged_facts.get("client_contact_name")),
        _norm(merged_facts.get("certificate_name")),
        _norm(merged_facts.get("certificate_level")),
        _norm(merged_facts.get("certificate_no")),
        _norm(merged_facts.get("major")),
        _norm(merged_facts.get("registered_major")),
        _norm(merged_facts.get("registered_cert_name")),
        _norm(merged_facts.get("registered_cert_no")),
        _norm(merged_facts.get("title_level")),
        _norm(merged_facts.get("title_major")),
        _norm(merged_facts.get("title_cert_no")),
        _norm(merged_facts.get("safety_cert_no")),
        _norm(merged_facts.get("education")),
        _norm(merged_facts.get("graduation_school")),
        _norm(merged_facts.get("graduation_major")),
        _norm(merged_facts.get("project_manager_name")),
        _norm(merged_facts.get("remarks")),
        " ".join(discipline_tags),
        " ".join(_norm(r["name"]) for r in basis_rows[:20]),
        " ".join(_norm(it.get("title_or_summary") or it.get("title") or "") for it in sub_items[:30]),
        " ".join(snippets[:2]),
    ]
    search_text = " ".join(p for p in search_parts if p)[:4000]

    return {
        "entity_id": eid,
        "group_key": group_key,
        "category": category,
        "sub_type": sub_type,
        "title": title[:240],
        "status": status,
        "verification_status": verification_status,
        "summary_text": summary_text,
        "search_text": search_text,
        "contract_code": contract_code,
        "client_name": client_name,
        "sign_year": sign_year,
        "amount_wan": amount_wan,
        "person_name": person_name,
        "employment_status": emp_status,
        "dispatch_status": disp_status,
        "discipline_tags": discipline_tags,
        "structured_facts": merged_facts,
        "evidence_flags_mask": mask,
        "missing_flags": missing,
        "page_count": len(basis_rows),
        "valid_from": vf,
        "valid_through": vt,
        "sub_items": sub_items,
        "basis_rows": basis_rows,
        "all_rows": rows,
    }


def upsert_entity_version(connection, payload: dict, *, revision: int, actor_id: str | None = None) -> None:
    """SCD Type 2 upsert: update in-place if already at `revision`, else close old & insert new."""
    eid = payload["entity_id"]
    current = connection.execute(
        "SELECT version_id, from_rev FROM archive_entities WHERE entity_id = %s AND to_rev IS NULL FOR UPDATE",
        (eid,),
    ).fetchone()
    cols = (
        payload["group_key"], payload["category"], payload["sub_type"], payload["title"],
        payload["status"], payload["verification_status"], payload["summary_text"], payload["search_text"],
        payload["contract_code"], payload["client_name"], payload["sign_year"], payload["amount_wan"],
        payload["person_name"], payload["employment_status"], payload["dispatch_status"],
        payload["discipline_tags"], Jsonb(payload["structured_facts"]), payload["evidence_flags_mask"],
        payload["missing_flags"], payload["page_count"], payload["valid_from"], payload["valid_through"],
        actor_id,
    )
    if current is not None and int(current["from_rev"]) >= revision:
        connection.execute(
            """UPDATE archive_entities SET
                   group_key=%s, category=%s, sub_type=%s, title=%s, status=%s, verification_status=%s,
                   summary_text=%s, search_text=%s, contract_code=%s, client_name=%s, sign_year=%s,
                   amount_wan=%s, person_name=%s, employment_status=%s, dispatch_status=%s,
                   discipline_tags=%s, structured_facts=%s, evidence_flags_mask=%s, missing_flags=%s,
                   page_count=%s, valid_from=%s, valid_through=%s, updated_by=%s,
                   updated_at=clock_timestamp()
                WHERE version_id = %s""",
            (*cols, current["version_id"]),
        )
        return
    if current is not None:
        connection.execute(
            "UPDATE archive_entities SET to_rev = %s WHERE version_id = %s",
            (revision, current["version_id"]),
        )
    connection.execute(
        """INSERT INTO archive_entities (
               entity_id, group_key, category, sub_type, title, status, verification_status,
               summary_text, search_text, contract_code, client_name, sign_year, amount_wan,
               person_name, employment_status, dispatch_status, discipline_tags, structured_facts,
               evidence_flags_mask, missing_flags, page_count, valid_from, valid_through,
               from_rev, to_rev, updated_by
           ) VALUES (
               %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s
           )""",
        (eid, *cols[:-1], revision, actor_id),
    )


def upsert_contract_sub_items(connection, entity_id: str, sub_items: list[dict], *, revision: int) -> int:
    """SCD Type 2 replace of a contract's sub-items at `revision`."""
    connection.execute(
        """DELETE FROM contract_sub_items WHERE entity_id = %s AND to_rev IS NULL AND from_rev >= %s""",
        (entity_id, revision),
    )
    connection.execute(
        """UPDATE contract_sub_items SET to_rev = %s
            WHERE entity_id = %s AND to_rev IS NULL AND from_rev < %s""",
        (revision, entity_id, revision),
    )
    if not sub_items:
        return 0
    rows_to_insert = []
    for pos, item in enumerate(sub_items, 1):
        summary = _norm(item.get("title_or_summary") or item.get("summary") or item.get("title"))[:600]
        if not summary:
            continue
        sub_id = _norm(item.get("sub_item_id")) or f"{entity_id}#sub-{pos:03d}"
        disc = _norm(item.get("discipline_tag")) or None
        amt = _to_decimal_wan(item.get("amount_wan"))
        params = item.get("key_params") if isinstance(item.get("key_params"), dict) else {}
        src_pages = [int(p) for p in (item.get("source_pages") or ()) if isinstance(p, int) and p >= 1]
        quote = _norm(item.get("source_quote"))[:400] or None
        rows_to_insert.append((sub_id, entity_id, pos, disc, summary, amt, Jsonb(params), src_pages, quote, revision))
    if rows_to_insert:
        connection.cursor().executemany(
            """INSERT INTO contract_sub_items (
                   sub_item_id, entity_id, position, discipline_tag, title_or_summary,
                   amount_wan, key_params, source_pages, source_quote, from_rev, to_rev
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL)""",
            rows_to_insert,
        )
    return len(rows_to_insert)


def _sync_child_records(connection, payload: dict, *, store=None, revision: int) -> None:
    eid = payload["entity_id"]
    cat = payload["category"]
    all_rows = payload["all_rows"]

    # Sync documents & pages (extracting native text for PDFs lazily once per sha256)
    doc_purpose = "technical_reference" if cat == "technical_reference" else "archive_original"
    existing_docs = {
        r["document_id"]: (r["sha256"], r["page_count"], r["material_version"])
        for r in connection.execute(
            "SELECT document_id, sha256, page_count, material_version FROM archive_documents WHERE entity_id = %s",
            (eid,),
        ).fetchall()
    }
    keep_doc_ids: set[str] = set()
    for row in all_rows:
        doc_id = f"mat-{row['material_id']}"
        keep_doc_ids.add(doc_id)
        prev = existing_docs.get(doc_id)
        fmt = row["format"]
        sha = row["sha256"]
        sf = row.get("structured_facts") or {}
        role = _norm(sf.get("page_role"))
        page_count = prev[1] if (prev and prev[0] == sha) else 1
        pdf_pages: list[tuple[int, str, int, int]] = []
        if fmt == "pdf" and (prev is None or prev[0] != sha) and store is not None:
            try:
                pdf_path = store.resolve(row["path"])
                if pdf_path.is_file():
                    pdf_pages = extract_pdf_native_pages(pdf_path)
                    if pdf_pages:
                        page_count = len(pdf_pages)
            except Exception:
                pdf_pages = []
        sm = row.get("source_metadata") or {}
        if sm.get("doc_purpose") in {"archive_original", "export_template", "technical_reference"}:
            row_purpose = sm["doc_purpose"]
        else:
            row_purpose = doc_purpose

        connection.execute(
            """INSERT INTO archive_documents (
                   document_id, entity_id, material_id, material_version, artifact_id,
                   original_filename, file_format, sha256, size_bytes, storage_path,
                   page_count, doc_purpose, status, updated_at
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())
               ON CONFLICT (document_id) DO UPDATE SET
                   entity_id = EXCLUDED.entity_id,
                   material_version = EXCLUDED.material_version,
                   artifact_id = EXCLUDED.artifact_id,
                   original_filename = EXCLUDED.original_filename,
                   file_format = EXCLUDED.file_format,
                   sha256 = EXCLUDED.sha256,
                   size_bytes = EXCLUDED.size_bytes,
                   storage_path = EXCLUDED.storage_path,
                   page_count = EXCLUDED.page_count,
                   doc_purpose = EXCLUDED.doc_purpose,
                   status = EXCLUDED.status,
                   updated_at = clock_timestamp()""",
            (doc_id, eid, row["material_id"], row["version"], row["artifact_id"],
             row.get("filename") or row["name"], fmt, sha, row["size_bytes"],
             row["path"], page_count, row_purpose, row["status"]),
        )
        if fmt == "pdf" and pdf_pages:
            connection.cursor().executemany(
                """INSERT INTO archive_pages (
                       page_id, document_id, entity_id, material_id, material_version,
                       page_no, page_role, native_text, image_sha256, width, height, status, updated_at
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s,%s,%s,clock_timestamp())
                   ON CONFLICT (document_id, page_no) DO UPDATE SET
                       entity_id = EXCLUDED.entity_id,
                       material_version = EXCLUDED.material_version,
                       page_role = CASE WHEN archive_pages.page_role <> '' THEN archive_pages.page_role ELSE EXCLUDED.page_role END,
                       native_text = CASE WHEN EXCLUDED.native_text <> '' THEN EXCLUDED.native_text ELSE archive_pages.native_text END,
                       width = EXCLUDED.width, height = EXCLUDED.height,
                       status = EXCLUDED.status, updated_at = clock_timestamp()""",
                [
                    (f"{doc_id}:p{pno:05d}", doc_id, eid, row["material_id"], row["version"],
                     pno, role if pno == 1 else "", ntext, w, h, row["status"])
                    for pno, ntext, w, h in pdf_pages
                ],
            )
        elif fmt == "pdf" and prev is not None and prev[0] == sha and prev[2] != row["version"]:
            connection.execute(
                """UPDATE archive_pages
                      SET entity_id = %s, material_version = %s, status = %s, updated_at = clock_timestamp()
                    WHERE document_id = %s""",
                (eid, row["version"], row["status"], doc_id),
            )
        elif prev is None or prev[0] != sha or prev[2] != row["version"]:
            native_hint = _norm(sm.get("native_text"))
            img_sha = sha if fmt in {"png", "jpeg"} else None
            src_page = sm.get("source_page")
            pno = int(src_page) if isinstance(src_page, int) and src_page >= 1 else 1
            connection.execute(
                """INSERT INTO archive_pages (
                       page_id, document_id, entity_id, material_id, material_version,
                       page_no, page_role, native_text, image_sha256, status, updated_at
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())
                   ON CONFLICT (document_id, page_no) DO UPDATE SET
                       entity_id = EXCLUDED.entity_id,
                       material_version = EXCLUDED.material_version,
                       page_role = EXCLUDED.page_role,
                       native_text = CASE WHEN EXCLUDED.native_text <> '' THEN EXCLUDED.native_text ELSE archive_pages.native_text END,
                       image_sha256 = EXCLUDED.image_sha256,
                       status = EXCLUDED.status, updated_at = clock_timestamp()""",
                (f"{doc_id}:p{pno:05d}", doc_id, eid, row["material_id"], row["version"],
                 pno, role, native_hint, img_sha, row["status"]),
            )
    stale_docs = [did for did in existing_docs if did not in keep_doc_ids]
    if stale_docs:
        connection.execute("DELETE FROM archive_documents WHERE document_id = ANY(%s)", (stale_docs,))

    # Sync contract sub-items & multi-role personnel bindings
    if cat == "performance_contract":
        if payload["sub_items"]:
            upsert_contract_sub_items(connection, eid, payload["sub_items"], revision=revision)
        attested_roles: list[dict] = []
        raw_roles = payload["structured_facts"].get("personnel_roles")
        if isinstance(raw_roles, list):
            for entry in raw_roles:
                if not isinstance(entry, dict):
                    continue
                pname = _norm(entry.get("person_name"))[:80]
                if not pname or len(pname) < 2:
                    continue
                if is_non_technical_signatory_role(entry.get("role_name")):
                    continue
                rcat, rname = normalize_personnel_role_category(entry.get("role_name"), entry.get("role_category"))
                attested_roles.append({
                    "person_name": pname,
                    "role_category": rcat,
                    "role_name": rname,
                    "evidence_source": "document_attested",
                    "source_pages": [int(p) for p in (entry.get("source_pages") or ()) if isinstance(p, int) and p >= 1],
                    "source_quote": _norm(entry.get("source_quote"))[:300] or None,
                })
        pm = _norm(payload["structured_facts"].get("project_manager_name"))[:80]
        if pm and len(pm) >= 2 and not any(
            r["person_name"] == pm and r["role_category"] == "project_manager" for r in attested_roles
        ):
            attested_roles.insert(0, {
                "person_name": pm,
                "role_category": "project_manager",
                "role_name": "项目经理",
                "evidence_source": "document_attested",
                "source_pages": [],
                "source_quote": None,
            })
        upsert_contract_personnel_roles(
            connection,
            eid,
            attested_roles,
            replace_source="document_attested",
            preserve_manual=True,
        )

    # Sync personnel certificates, continuous social security history & auto-relink historical contracts
    if cat == "personnel_social_security":
        if payload.get("person_name"):
            relink_contracts_for_person(
                connection,
                person_entity_id=eid,
                person_name=payload["person_name"],
            )
        active_cert_ids: set[str] = set()
        for row in all_rows:
            sf = row.get("structured_facts") or {}
            is_active = row["status"] == "active"
            pname = _norm(sf.get("person_name")) or payload["person_name"]
            cname = _norm(sf.get("certificate_name"))
            if cname:
                cid = f"cert-{row['material_id']}"
                active_cert_ids.add(cid)
                connection.execute(
                    """INSERT INTO personnel_certificates (
                           cert_id, entity_id, person_name, cert_name, cert_level, major, cert_no,
                           valid_from, valid_through, source_material_id, verification_status, is_active, updated_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())
                       ON CONFLICT (cert_id) DO UPDATE SET
                           entity_id = EXCLUDED.entity_id, person_name = EXCLUDED.person_name,
                           cert_name = EXCLUDED.cert_name, cert_level = EXCLUDED.cert_level,
                           major = EXCLUDED.major, cert_no = EXCLUDED.cert_no,
                           valid_from = EXCLUDED.valid_from, valid_through = EXCLUDED.valid_through,
                           verification_status = EXCLUDED.verification_status,
                           is_active = EXCLUDED.is_active, updated_at = clock_timestamp()""",
                    (cid, eid, pname, cname[:240],
                     _norm(sf.get("certificate_level") or sf.get("title_level") or sf.get("cp_level")) or None,
                     _norm(sf.get("major") or sf.get("registered_major")) or None,
                     _norm(sf.get("certificate_no")) or None,
                     row.get("valid_from"), row.get("valid_through"),
                     row["material_id"], payload["verification_status"], is_active),
                )
            ss_parsed = parse_ss_daterange(sf.get("social_security_period"))
            if ss_parsed is not None:
                rng, label = ss_parsed
                # Preserve historical SS records across new monthly uploads by keying on (material_id, label)
                rid = f"ss-{row['material_id']}-{label}"
                connection.execute(
                    """INSERT INTO personnel_social_security (
                           record_id, entity_id, person_name, coverage_range, period_label,
                           source_material_id, is_active, updated_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,clock_timestamp())
                       ON CONFLICT (record_id) DO UPDATE SET
                           entity_id = EXCLUDED.entity_id,
                           person_name = EXCLUDED.person_name,
                           coverage_range = EXCLUDED.coverage_range,
                           is_active = EXCLUDED.is_active,
                           updated_at = clock_timestamp()""",
                    (rid, eid, pname, rng, label, row["material_id"], is_active),
                )
        if active_cert_ids:
            connection.execute(
                """UPDATE personnel_certificates SET is_active = false, updated_at = clock_timestamp()
                    WHERE entity_id = %s AND NOT (cert_id = ANY(%s)) AND is_active""",
                (eid, list(active_cert_ids)),
            )


def sync_entity_from_materials(
    connection,
    *,
    category: str,
    group_key: str | None,
    material_id: str | None = None,
    actor_id: str | None = None,
    store=None,
    reason: str = "material_changed",
    enqueue_outbox: bool = True,
) -> str | None:
    """O(group_size) sync of one archive entity from company_material_versions."""
    from .library_m3 import _MATERIALS

    if group_key:
        rows = connection.execute(
            _MATERIALS + """
            WHERE v.category = %s AND v.group_key = %s
              AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            ORDER BY v.material_id
            """,
            (category, group_key),
        ).fetchall()
    elif material_id:
        rows = connection.execute(
            _MATERIALS + """
            WHERE v.material_id = %s
              AND v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
            """,
            (material_id,),
        ).fetchall()
    else:
        return None

    eid = entity_id_for(category, group_key, material_id)
    rev = current_catalog_revision(connection)
    if not rows:
        # Close entity version if all member materials moved to another group/category
        cur = connection.execute(
            "SELECT version_id, from_rev FROM archive_entities WHERE entity_id = %s AND to_rev IS NULL FOR UPDATE",
            (eid,),
        ).fetchone()
        if cur is not None:
            if int(cur["from_rev"]) >= rev:
                rev = bump_catalog_revision(connection)
            connection.execute("UPDATE archive_entities SET to_rev = %s WHERE version_id = %s", (rev, cur["version_id"]))
        if enqueue_outbox:
            enqueue_entity_outbox(connection, eid, reason="entity_emptied", revision=rev)
        return eid

    shas = [r["sha256"] for r in rows if r.get("sha256")]
    ocr_map = cached_page_ocr_texts(connection, shas) if category == "performance_contract" else {}
    # Check reviewed card override if present
    candidate_gids = [eid]
    if len(rows) == 1:
        candidate_gids.append(f"library-image-{rows[0]['material_id']}-{rows[0]['version']}")
    ov_row = connection.execute(
        """SELECT DISTINCT ON (group_id) group_id, source_sha256::text[] AS source_sha256, card
             FROM company_archive_card_overrides
            WHERE group_id = ANY(%s)
            ORDER BY group_id, revision DESC LIMIT 1""",
        (candidate_gids,),
    ).fetchone()
    override_card = None
    active_shas = [r["sha256"] for r in sorted((r for r in rows if r["status"] == "active"), key=lambda r: (r["name"], r["material_id"]))]
    if ov_row and ov_row["source_sha256"] == active_shas:
        override_card = ov_row["card"]

    extra_roles_rows = connection.execute(
        """SELECT page_role FROM archive_pages
            WHERE entity_id = %s AND status = 'active' AND page_role <> ''""",
        (eid,),
    ).fetchall()
    extra_roles = [
        r["page_role"]
        for r in extra_roles_rows
        if r.get("page_role") and not is_auxiliary_page_role(r["page_role"])
    ]

    payload = _merge_entity_rows(
        category, group_key, rows, override_card=override_card, ocr_by_sha=ocr_map, extra_page_roles=extra_roles
    )
    upsert_entity_version(connection, payload, revision=rev, actor_id=actor_id)
    _sync_child_records(connection, payload, store=store, revision=rev)
    if enqueue_outbox:
        enqueue_entity_outbox(connection, eid, reason=reason, revision=rev)
    return eid


def backfill_archive_entities(connection, *, library=None, enqueue_outbox: bool = False) -> dict[str, int]:
    """Idempotently backfill normalized archive_entities + child tables from legacy materials."""
    from .library_m3 import _MATERIALS

    rows = connection.execute(
        _MATERIALS + """
        WHERE v.version = (SELECT max(n.version) FROM company_material_versions n WHERE n.material_id = v.material_id)
        ORDER BY v.category, v.group_key NULLS LAST, v.material_id
        """
    ).fetchall()
    grouped: dict[tuple[str, str | None, str | None], list[dict]] = defaultdict(list)
    for row in rows:
        key = (row["category"], row["group_key"], None if row["group_key"] else row["material_id"])
        grouped[key].append(row)

    # Also warm archive_page_ocr for any existing verified deepseek OCR receipts if library given
    ocr_warmed = 0
    if library is not None:
        from .archive_assistant_ocr import _directory, certified_archive_excerpt
        seen_shas = set()
        for row in rows:
            sha = row["sha256"]
            if row["format"] != "png" or sha in seen_shas:
                continue
            seen_shas.add(sha)
            receipt_path = _directory(library, sha, "deepseek") / "success.json"
            if not receipt_path.is_file():
                continue
            exists = connection.execute("SELECT 1 FROM archive_page_ocr WHERE image_sha256 = %s", (sha,)).fetchone()
            if exists:
                continue
            text = None
            try:
                from .archive_assistant_ocr import _hit, _image

                img_bytes, w, h = _image(library._checked_path(row), sha)
                text = _hit(library, img_bytes, sha, w, h, "deepseek")
            except Exception:
                text = certified_archive_excerpt(library, row)
            if text:
                rec = json.loads(receipt_path.read_bytes())
                intent = json.loads((_directory(library, sha, "deepseek") / "intent.json").read_bytes())
                record_verified_page_ocr(
                    connection,
                    image_sha256=sha,
                    mode="deepseek",
                    engine_fingerprint=intent.get("engine", "unknown"),
                    call_id=rec.get("call_id", "unknown"),
                    request_sha256=intent.get("request_sha256"),
                    response_sha256=(rec.get("raw_response") or {}).get("sha256"),
                    text_sha256=rec.get("text_sha256", hashlib.sha256(text.encode("utf-8")).hexdigest()),
                    cleaned_text=text,
                )
                ocr_warmed += 1

    all_shas = [r["sha256"] for r in rows if r.get("sha256")]
    ocr_map = cached_page_ocr_texts(connection, all_shas)
    rev = current_catalog_revision(connection)
    store = library.store if library is not None else None
    synced = 0
    for (cat, gkey, mid), members in grouped.items():
        payload = _merge_entity_rows(cat, gkey, members, ocr_by_sha=ocr_map if cat == "performance_contract" else None)
        upsert_entity_version(connection, payload, revision=rev)
        _sync_child_records(connection, payload, store=store, revision=rev)
        if enqueue_outbox:
            enqueue_entity_outbox(connection, payload["entity_id"], reason="backfill", revision=rev)
        synced += 1
    return {"entities_synced": synced, "materials_scanned": len(rows), "ocr_warmed": ocr_warmed, "catalog_revision": rev}


# ---------------------------------------------------------------------------
# Fast server-side paginated entity & lazy page queries (with SCD Type 2)
# ---------------------------------------------------------------------------

def _entity_row_view(row: dict) -> dict:
    amt = row.get("amount_wan")
    return {
        "entity_id": row["entity_id"],
        "group_key": row["group_key"],
        "category": row["category"],
        "sub_type": row["sub_type"],
        "sub_type_label": _SUB_TYPE_LABELS_ZH.get(row["sub_type"] or "", row["sub_type"] or ""),
        "title": row["title"],
        "status": row["status"],
        "verification_status": row["verification_status"],
        "summary_text": row["summary_text"],
        "contract_code": row["contract_code"],
        "client_name": row["client_name"],
        "sign_year": row["sign_year"],
        "amount_wan": float(amt) if amt is not None else None,
        "person_name": row["person_name"],
        "employment_status": row["employment_status"],
        "dispatch_status": row["dispatch_status"],
        "discipline_tags": list(row.get("discipline_tags") or ()),
        "structured_facts": dict(row.get("structured_facts") or {}),
        "evidence_flags_mask": int(row.get("evidence_flags_mask") or 0),
        "missing_flags": list(row.get("missing_flags") or ()),
        "page_count": int(row.get("page_count") or 0),
        "valid_from": row["valid_from"].isoformat() if row.get("valid_from") else None,
        "valid_through": row["valid_through"].isoformat() if row.get("valid_through") else None,
        "from_rev": int(row["from_rev"]),
        "to_rev": int(row["to_rev"]) if row.get("to_rev") is not None else None,
        "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }


def resolve_personnel_name_candidates(
    connection,
    person_name: str,
) -> tuple[str | None, str, list[str]]:
    """Resolve a person name against active (and fallback non-deleted) personnel entities.

    Returns `(person_entity_id, binding_status, candidate_person_ids)`:
      - 1 exact active match -> `(entity_id, 'confirmed', [])`
      - >=2 matches -> `(None, 'ambiguous', [entity_ids...])`
      - 0 matches -> `(None, 'unlinked', [])`
    """
    clean = _norm(person_name)[:80]
    if not clean:
        return None, "unlinked", []
    rows = connection.execute(
        """SELECT entity_id, COALESCE(employment_status, 'unknown') AS employment_status, status
             FROM archive_entities
            WHERE category = 'personnel_social_security'
              AND person_name = %s
              AND to_rev IS NULL
            ORDER BY (status = 'active') DESC,
                     (COALESCE(employment_status, 'unknown') <> 'resigned') DESC,
                     entity_id ASC""",
        (clean,),
    ).fetchall()
    if not rows:
        return None, "unlinked", []
    active_non_resigned = [
        r for r in rows
        if r["status"] == "active" and r["employment_status"] != "resigned"
    ]
    pool = active_non_resigned if active_non_resigned else rows
    if len(pool) == 1:
        return pool[0]["entity_id"], "confirmed", []
    return None, "ambiguous", [r["entity_id"] for r in pool[:20]]


def upsert_contract_personnel_roles(
    connection,
    contract_entity_id: str,
    roles: list[dict],
    *,
    replace_source: str = "document_attested",
    preserve_manual: bool = True,
) -> list[dict]:
    """Upsert multi-role contract-to-personnel bindings with duplicate/unlinked disambiguation.

    - `replace_source='document_attested'`: refreshes attested rows while keeping existing
      `manual_claimed` rows and preserving any user-resolved `confirmed`/`external_ignored` choices.
    - `replace_source='all'`: replaces all bindings for the contract (used by user edit API).
    """
    existing_rows = connection.execute(
        """SELECT role_id, person_entity_id, person_name, role_category, role_name,
                  binding_status, evidence_source, candidate_person_ids, source_pages, source_quote
             FROM contract_personnel_roles
            WHERE contract_entity_id = %s""",
        (contract_entity_id,),
    ).fetchall()
    existing_by_key: dict[tuple[str, str], dict] = {}
    preserved_manual: list[dict] = []
    for er in existing_rows:
        key = (_norm(er["person_name"]), str(er.get("role_category") or "project_manager"))
        existing_by_key[key] = dict(er)
        if replace_source == "document_attested" and preserve_manual and er.get("evidence_source") == "manual_claimed":
            preserved_manual.append(dict(er))

    prepared: list[dict] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for idx, entry in enumerate(roles or ()):
        if not isinstance(entry, dict):
            continue
        raw_person_eid = _norm(entry.get("person_entity_id")) or None
        raw_name = _norm(entry.get("person_name"))[:80]
        raw_evidence = str(entry.get("evidence_source") or ("manual_claimed" if replace_source == "all" else "document_attested"))
        evidence_source = raw_evidence if raw_evidence in VALID_EVIDENCE_SOURCES else "manual_claimed"
        raw_status = str(entry.get("binding_status") or "")
        rcat, rname = normalize_personnel_role_category(entry.get("role_name"), entry.get("role_category"))

        # Validate explicit person_entity_id if supplied
        person_eid = raw_person_eid
        person_name = raw_name
        if person_eid:
            prow = connection.execute(
                """SELECT entity_id, person_name, title
                     FROM archive_entities
                    WHERE entity_id = %s AND category = 'personnel_social_security' AND to_rev IS NULL
                    LIMIT 1""",
                (person_eid,),
            ).fetchone()
            if prow is not None:
                if not person_name:
                    person_name = _norm(prow["person_name"] or prow["title"])[:80]
            else:
                person_eid = None

        if not person_name:
            continue

        candidate_ids: list[str] = []
        if raw_status == "external_ignored":
            binding_status = "external_ignored"
            person_eid = None
        elif person_eid:
            binding_status = "confirmed"
        else:
            prev = existing_by_key.get((person_name, rcat))
            if (
                replace_source == "document_attested"
                and preserve_manual
                and prev is not None
                and prev.get("binding_status") in {"confirmed", "external_ignored"}
            ):
                binding_status = str(prev["binding_status"])
                person_eid = prev.get("person_entity_id")
                candidate_ids = list(prev.get("candidate_person_ids") or ())
            else:
                person_eid, binding_status, candidate_ids = resolve_personnel_name_candidates(connection, person_name)

        dedup_key = (person_eid or person_name, rcat, rname)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        pages = sorted({
            int(p) for p in (entry.get("source_pages") or ())
            if isinstance(p, int) and 1 <= p <= 10000
        })[:20]
        quote = _norm(entry.get("source_quote"))[:300] or None
        key_hash = hashlib.sha1(f"{contract_entity_id}:{rcat}:{rname}:{person_eid or person_name}:{idx}".encode("utf-8")).hexdigest()[:16]
        role_id = f"{contract_entity_id}:{rcat}:{key_hash}"
        prepared.append({
            "role_id": role_id,
            "contract_entity_id": contract_entity_id,
            "person_entity_id": person_eid,
            "person_name": person_name,
            "role_category": rcat,
            "role_name": rname,
            "binding_status": binding_status if binding_status in VALID_BINDING_STATUSES else "unlinked",
            "evidence_source": evidence_source,
            "candidate_person_ids": candidate_ids,
            "source_pages": pages,
            "source_quote": quote,
        })

    if replace_source == "document_attested" and preserved_manual:
        for pm_row in preserved_manual:
            dedup_key = (pm_row.get("person_entity_id") or _norm(pm_row["person_name"]),
                         str(pm_row.get("role_category") or "project_manager"),
                         _norm(pm_row.get("role_name")))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            prepared.append(pm_row)

    connection.execute("DELETE FROM contract_personnel_roles WHERE contract_entity_id = %s", (contract_entity_id,))
    for item in prepared:
        connection.execute(
            """INSERT INTO contract_personnel_roles (
                   role_id, contract_entity_id, person_entity_id, person_name,
                   role_category, role_name, binding_status, evidence_source,
                   candidate_person_ids, source_pages, source_quote, updated_at
               ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp())""",
            (
                item["role_id"],
                contract_entity_id,
                item["person_entity_id"],
                item["person_name"],
                item["role_category"],
                item["role_name"],
                item["binding_status"],
                item["evidence_source"],
                list(item.get("candidate_person_ids") or ()),
                list(item.get("source_pages") or ()),
                item.get("source_quote"),
            ),
        )
    return prepared


def relink_contracts_for_person(
    connection,
    *,
    person_entity_id: str,
    person_name: str,
) -> int:
    """Auto-relink pending (`unlinked`/`ambiguous`) contract personnel rows when a person is added/updated."""
    clean = _norm(person_name)[:80]
    if not clean:
        return 0
    resolved_eid, new_status, candidates = resolve_personnel_name_candidates(connection, clean)
    cur = connection.execute(
        """UPDATE contract_personnel_roles
              SET person_entity_id = %s,
                  binding_status = %s,
                  candidate_person_ids = %s,
                  updated_at = clock_timestamp()
            WHERE person_name = %s
              AND binding_status IN ('unlinked', 'ambiguous')""",
        (resolved_eid, new_status, candidates, clean),
    )
    return int(cur.rowcount or 0)


def _list_available_personnel_choices(connection) -> list[dict]:
    rows = connection.execute(
        """SELECT entity_id, person_name, title, status, employment_status, dispatch_status, structured_facts
             FROM archive_entities
            WHERE category = 'personnel_social_security' AND to_rev IS NULL
            ORDER BY (status = 'active') DESC,
                     (COALESCE(employment_status, 'unknown') <> 'resigned') DESC,
                     COALESCE(person_name, title) ASC, entity_id ASC"""
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        sf = r.get("structured_facts") if isinstance(r.get("structured_facts"), dict) else {}
        out.append({
            "entity_id": r["entity_id"],
            "person_name": r["person_name"] or r["title"],
            "title": r["title"],
            "status": r["status"],
            "employment_status": r["employment_status"] or "unknown",
            "dispatch_status": r["dispatch_status"] or "unknown",
            "highest_title": sf.get("title_level") or sf.get("certificate_level") or "",
            "cp_level": sf.get("cp_level") or "",
            "major": sf.get("major") or sf.get("registered_major") or sf.get("title_major") or sf.get("graduation_major") or "",
        })
    return out


def get_entity_personnel_roles(connection, entity_id: str) -> dict:
    """Return contract role bindings (+ candidate disambiguation) OR a person's related contracts."""
    ent = connection.execute(
        """SELECT entity_id, category, title, person_name, status
             FROM archive_entities
            WHERE entity_id = %s AND to_rev IS NULL
            LIMIT 1""",
        (entity_id,),
    ).fetchone()
    if ent is None:
        return {"entity": None, "roles": [], "related_contracts": [], "available_people": []}

    cat = ent["category"]
    if cat == "performance_contract":
        available = _list_available_personnel_choices(connection)
        by_eid = {p["entity_id"]: p for p in available}
        rows = connection.execute(
            """SELECT role_id, contract_entity_id, person_entity_id, person_name,
                      role_category, role_name, binding_status, evidence_source,
                      candidate_person_ids, source_pages, source_quote, updated_at
                 FROM contract_personnel_roles
                WHERE contract_entity_id = %s
                ORDER BY
                    CASE role_category
                        WHEN 'project_manager' THEN 1
                        WHEN 'technical_lead' THEN 2
                        WHEN 'specialist' THEN 3
                        ELSE 4
                    END,
                    role_id ASC""",
            (entity_id,),
        ).fetchall()
        roles_out: list[dict] = []
        for r in rows:
            cand_ids = list(r.get("candidate_person_ids") or ())
            if r.get("binding_status") == "ambiguous" and not cand_ids:
                cand_ids = [p["entity_id"] for p in available if p["person_name"] == r["person_name"]]
            roles_out.append({
                "role_id": r["role_id"],
                "contract_entity_id": r["contract_entity_id"],
                "person_entity_id": r["person_entity_id"],
                "person_name": r["person_name"],
                "role_category": r.get("role_category") or "project_manager",
                "role_name": r["role_name"],
                "binding_status": r.get("binding_status") or ("confirmed" if r["person_entity_id"] else "unlinked"),
                "evidence_source": r.get("evidence_source") or "document_attested",
                "candidate_person_ids": cand_ids,
                "candidate_people": [by_eid[cid] for cid in cand_ids if cid in by_eid],
                "bound_person": by_eid.get(r["person_entity_id"]) if r["person_entity_id"] else None,
                "source_pages": [int(p) for p in (r.get("source_pages") or ())],
                "source_quote": r.get("source_quote"),
                "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
            })
        return {
            "entity": dict(ent),
            "roles": roles_out,
            "related_contracts": [],
            "available_people": available,
        }

    if cat == "personnel_social_security":
        pname = _norm(ent.get("person_name") or ent.get("title"))
        rows = connection.execute(
            """SELECT r.role_id, r.contract_entity_id, r.person_entity_id, r.person_name,
                      r.role_category, r.role_name, r.binding_status, r.evidence_source,
                      r.source_pages, r.source_quote,
                      e.title AS contract_title, e.contract_code, e.client_name,
                      e.sign_year, e.amount_wan, e.status AS contract_status,
                      e.verification_status, e.structured_facts AS contract_facts
                 FROM contract_personnel_roles r
                 JOIN archive_entities e
                   ON e.entity_id = r.contract_entity_id
                  AND e.to_rev IS NULL
                  AND e.category = 'performance_contract'
                WHERE r.binding_status <> 'external_ignored'
                  AND (r.person_entity_id = %s OR (r.person_entity_id IS NULL AND r.person_name = %s))
                ORDER BY e.sign_year DESC NULLS LAST, e.amount_wan DESC NULLS LAST, r.role_id ASC""",
            (entity_id, pname),
        ).fetchall()
        related = []
        for r in rows:
            cf = r.get("contract_facts") if isinstance(r.get("contract_facts"), dict) else {}
            related.append({
                "role_id": r["role_id"],
                "contract_entity_id": r["contract_entity_id"],
                "contract_title": r["contract_title"],
                "contract_code": r["contract_code"],
                "client_name": r["client_name"],
                "client_contact_name": cf.get("client_contact_name") or None,
                "client_contact_phone": cf.get("client_contact_phone") or None,
                "project_overview": cf.get("project_overview") or None,
                "sign_year": r["sign_year"],
                "amount_wan": float(r["amount_wan"]) if r.get("amount_wan") is not None else None,
                "contract_status": r["contract_status"],
                "verification_status": r["verification_status"],
                "role_category": r.get("role_category") or "project_manager",
                "role_name": r["role_name"],
                "binding_status": r.get("binding_status") or ("confirmed" if r["person_entity_id"] else "unlinked"),
                "evidence_source": r.get("evidence_source") or "document_attested",
                "source_pages": [int(p) for p in (r.get("source_pages") or ())],
                "source_quote": r.get("source_quote"),
            })
        return {
            "entity": dict(ent),
            "roles": [],
            "related_contracts": related,
            "available_people": [],
        }

    return {"entity": dict(ent), "roles": [], "related_contracts": [], "available_people": []}


def replace_entity_personnel_roles(
    connection,
    entity_id: str,
    roles: list[dict],
) -> dict:
    """Replace contract_personnel_roles for a performance contract and refresh primary PM fact/search text."""
    ent = connection.execute(
        """SELECT entity_id, category, structured_facts, search_text
             FROM archive_entities
            WHERE entity_id = %s AND to_rev IS NULL
            LIMIT 1""",
        (entity_id,),
    ).fetchone()
    if ent is None or ent["category"] != "performance_contract":
        raise ValueError("只能为业绩合同实体维护项目人员角色绑定。")

    saved = upsert_contract_personnel_roles(
        connection,
        entity_id,
        roles,
        replace_source="all",
        preserve_manual=False,
    )
    active_roles = [r for r in saved if r["binding_status"] != "external_ignored"]
    primary_pm = next(
        (r["person_name"] for r in active_roles if r["role_category"] == "project_manager"),
        None,
    )
    sf = dict(ent.get("structured_facts") or {})
    if primary_pm:
        sf["project_manager_name"] = primary_pm
    elif "project_manager_name" in sf and not any(r["role_category"] == "project_manager" for r in active_roles):
        sf.pop("project_manager_name", None)

    search_text = _norm(ent.get("search_text"))
    extra_names = [r["person_name"] for r in active_roles if r["person_name"] not in search_text]
    if extra_names:
        search_text = f"{search_text} {' '.join(extra_names)}".strip()[:4000]

    connection.execute(
        """UPDATE archive_entities
              SET structured_facts = %s,
                  search_text = %s,
                  updated_at = clock_timestamp()
            WHERE entity_id = %s AND to_rev IS NULL""",
        (Jsonb(sf), search_text, entity_id),
    )
    return get_entity_personnel_roles(connection, entity_id)


def query_entities(
    connection,
    *,
    revision: int | None = None,
    category: str | None = None,
    sub_type: str | None = None,
    status: str | None = None,
    verification_status: str | None = None,
    missing_flag: str | None = None,
    has_missing: bool | None = None,
    expiring_only: bool = False,
    year_from: int | None = None,
    year_to: int | None = None,
    amount_min: float | None = None,
    amount_max: float | None = None,
    keyword: str | None = None,
    discipline_tag: str | None = None,
    employment_status: str | None = None,
    dispatch_status: str | None = None,
    personnel_binding: str | None = None,
    person_name: str | None = None,
    person_role: str | None = None,
    include_resigned: bool = False,
    include_technical_reference: bool = True,
    sort_by: str = "updated_desc",
    page: int = 1,
    page_size: int = 50,
    include_total: bool = True,
) -> dict:
    """Server-side paginated query over archive_entities (supports historical SCD Type 2 revision)."""
    page = max(1, int(page))
    page_size = max(1, min(200, int(page_size)))
    where: list[str] = []
    params: list[object] = []

    if revision is None:
        where.append("to_rev IS NULL")
    else:
        where.append("from_rev <= %s AND (to_rev IS NULL OR to_rev > %s)")
        params.extend([int(revision), int(revision)])

    if category:
        where.append("category = %s")
        params.append(category)
    elif not include_technical_reference:
        where.append("category <> 'technical_reference'")
    if sub_type:
        where.append("sub_type = %s")
        params.append(sub_type)
    if status == "expiring":
        where.append("status = 'active' AND valid_through IS NOT NULL AND valid_through <= CURRENT_DATE + INTERVAL '90 days'")
    elif status:
        where.append("status = %s")
        params.append(status)
    _review_remarks_expr = (
        "(COALESCE(structured_facts->>'remarks', '') ~ "
        "'(【需核对】|【内网OCR低可信/风险页待核|【原件与台账存在差异待核】)' "
        "OR (verification_status <> 'ai_extracted' AND "
        "POSITION('金额取自发票目录名候选' IN COALESCE(structured_facts->>'remarks', '')) > 0))"
    )
    _needs_review_expr = (
        "(verification_status <> 'human_verified' AND ("
        "verification_status = 'pending_review' "
        f"OR {_review_remarks_expr} "
        "OR (category = 'performance_contract' AND verification_status = 'ai_extracted' "
        "AND (COALESCE(client_name, '') = '' OR amount_wan IS NULL OR sign_year IS NULL))"
        "))"
    )
    if verification_status == "needs_review":
        where.append(_needs_review_expr)
    elif verification_status == "unrecognized":
        where.append(
            f"(verification_status IN ('scanned_raw', 'auto_indexed') AND NOT {_review_remarks_expr})"
        )
    elif verification_status == "ai_extracted_clean":
        where.append(f"(verification_status = 'ai_extracted' AND NOT {_needs_review_expr})")
    elif verification_status:
        where.append("verification_status = %s")
        params.append(verification_status)
    if missing_flag:
        where.append("missing_flags @> ARRAY[%s]::text[]")
        params.append(missing_flag)
    if has_missing is True:
        where.append("cardinality(missing_flags) > 0")
    elif has_missing is False:
        where.append("cardinality(missing_flags) = 0")
    if expiring_only:
        where.append("valid_through IS NOT NULL AND valid_through <= CURRENT_DATE + INTERVAL '90 days'")
    if year_from is not None:
        where.append("sign_year >= %s")
        params.append(int(year_from))
    if year_to is not None:
        where.append("sign_year <= %s")
        params.append(int(year_to))
    if amount_min is not None:
        where.append("amount_wan >= %s")
        params.append(Decimal(str(amount_min)))
    if amount_max is not None:
        where.append("amount_wan <= %s")
        params.append(Decimal(str(amount_max)))
    if discipline_tag:
        where.append("discipline_tags @> ARRAY[%s]::text[]")
        params.append(discipline_tag)
    if employment_status:
        where.append("employment_status = %s")
        params.append(employment_status)
    elif not include_resigned and category == "personnel_social_security":
        where.append("COALESCE(employment_status, 'unknown') <> 'resigned'")
    if dispatch_status:
        where.append("dispatch_status = %s")
        params.append(dispatch_status)

    if personnel_binding == "pending":
        where.append(
            "EXISTS (SELECT 1 FROM contract_personnel_roles cpr "
            "WHERE cpr.contract_entity_id = archive_entities.entity_id "
            "AND cpr.binding_status IN ('ambiguous', 'unlinked'))"
        )
    elif personnel_binding == "bound":
        where.append(
            "EXISTS (SELECT 1 FROM contract_personnel_roles cpr "
            "WHERE cpr.contract_entity_id = archive_entities.entity_id "
            "AND cpr.binding_status = 'confirmed')"
        )
    elif personnel_binding == "unassigned":
        where.append(
            "category = 'performance_contract' AND NOT EXISTS ("
            "SELECT 1 FROM contract_personnel_roles cpr "
            "WHERE cpr.contract_entity_id = archive_entities.entity_id "
            "AND cpr.binding_status <> 'external_ignored')"
        )

    pname_filter = _norm(person_name)
    if pname_filter:
        req_cat, req_kw = parse_required_role(person_role)
        role_clauses = [
            "cpr.contract_entity_id = archive_entities.entity_id",
            "cpr.binding_status <> 'external_ignored'",
            "cpr.person_name = %s",
        ]
        params.append(pname_filter)
        if req_cat in {"project_manager", "technical_lead"}:
            role_clauses.append("cpr.role_category = %s")
            params.append(req_cat)
        elif req_cat == "specialist":
            if req_kw:
                esc_r = req_kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                role_clauses.append("(cpr.role_category = 'specialist' AND cpr.role_name ILIKE %s ESCAPE '\\')")
                params.append(f"%{esc_r}%")
            else:
                role_clauses.append("cpr.role_category = 'specialist'")
        where.append(f"EXISTS (SELECT 1 FROM contract_personnel_roles cpr WHERE {' AND '.join(role_clauses)})")

    kw = _norm(keyword)
    if kw:
        escaped = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        where.append("(lower(contract_code) = lower(%s) OR search_text ILIKE %s ESCAPE '\\')")
        params.extend([kw, like])

    order_map = {
        "updated_desc": "updated_at DESC, entity_id ASC",
        "needs_review_first": f"CASE WHEN {_needs_review_expr} THEN 0 ELSE 1 END ASC, amount_wan DESC NULLS LAST, updated_at DESC, entity_id ASC",
        "year_desc": "sign_year DESC NULLS LAST, amount_wan DESC NULLS LAST, entity_id ASC",
        "year_asc": "sign_year ASC NULLS LAST, entity_id ASC",
        "amount_desc": "amount_wan DESC NULLS LAST, sign_year DESC NULLS LAST, entity_id ASC",
        "amount_asc": "amount_wan ASC NULLS LAST, entity_id ASC",
        "title_asc": "title ASC, entity_id ASC",
        "expiry_asc": "valid_through ASC NULLS LAST, entity_id ASC",
    }
    order_sql = order_map.get(sort_by, order_map["updated_desc"])
    where_sql = " AND ".join(where)
    offset = (page - 1) * page_size

    rows = connection.execute(
        f"""SELECT entity_id, group_key, category, sub_type, title, status, verification_status,
                   summary_text, contract_code, client_name, sign_year, amount_wan, person_name,
                   employment_status, dispatch_status, discipline_tags, structured_facts,
                   evidence_flags_mask, missing_flags, page_count, valid_from, valid_through,
                   from_rev, to_rev, updated_at
              FROM archive_entities
             WHERE {where_sql}
             ORDER BY {order_sql}
             LIMIT %s OFFSET %s""",
        (*params, page_size + 1, offset),
    ).fetchall()
    has_more = len(rows) > page_size
    page_rows = rows[:page_size]

    if include_total:
        total = int(connection.execute(
            f"SELECT count(*) AS n FROM archive_entities WHERE {where_sql}",
            tuple(params),
        ).fetchone()["n"])
    else:
        total = offset + len(page_rows) + (1 if has_more else 0)

    items = [_entity_row_view(r) for r in page_rows]
    contract_eids = [it["entity_id"] for it in items if it["category"] == "performance_contract"]
    person_items = [it for it in items if it["category"] == "personnel_social_security"]
    if contract_eids:
        cpr_rows = connection.execute(
            """SELECT role_id, contract_entity_id, person_entity_id, person_name,
                      role_category, role_name, binding_status, evidence_source,
                      candidate_person_ids, source_pages
                 FROM contract_personnel_roles
                WHERE contract_entity_id = ANY(%s)
                ORDER BY
                    CASE role_category
                        WHEN 'project_manager' THEN 1
                        WHEN 'technical_lead' THEN 2
                        WHEN 'specialist' THEN 3
                        ELSE 4
                    END,
                    role_id ASC""",
            (contract_eids,),
        ).fetchall()
        by_cid: dict[str, list[dict]] = defaultdict(list)
        for cr in cpr_rows:
            by_cid[cr["contract_entity_id"]].append({
                "role_id": cr["role_id"],
                "person_entity_id": cr["person_entity_id"],
                "person_name": cr["person_name"],
                "role_category": cr.get("role_category") or "project_manager",
                "role_name": cr["role_name"],
                "binding_status": cr.get("binding_status") or ("confirmed" if cr["person_entity_id"] else "unlinked"),
                "evidence_source": cr.get("evidence_source") or "document_attested",
                "candidate_person_ids": list(cr.get("candidate_person_ids") or ()),
                "source_pages": [int(p) for p in (cr.get("source_pages") or ())],
            })
        for it in items:
            if it["category"] == "performance_contract":
                roles_list = by_cid.get(it["entity_id"], [])
                it["personnel_roles"] = roles_list
                it["pending_personnel_binding_count"] = sum(
                    1 for rr in roles_list if rr["binding_status"] in {"ambiguous", "unlinked"}
                )
    if person_items:
        p_eids = [it["entity_id"] for it in person_items]
        p_names = [it["person_name"] for it in person_items if it.get("person_name")]
        rel_rows = connection.execute(
            """SELECT r.person_entity_id, r.person_name, count(DISTINCT r.contract_entity_id)::int AS n
                 FROM contract_personnel_roles r
                 JOIN archive_entities e
                   ON e.entity_id = r.contract_entity_id AND e.to_rev IS NULL
                WHERE r.binding_status <> 'external_ignored'
                  AND (r.person_entity_id = ANY(%s) OR (r.person_entity_id IS NULL AND r.person_name = ANY(%s)))
                GROUP BY r.person_entity_id, r.person_name""",
            (p_eids, p_names),
        ).fetchall()
        count_by_eid: dict[str, int] = defaultdict(int)
        count_by_name: dict[str, int] = defaultdict(int)
        for rr in rel_rows:
            if rr["person_entity_id"]:
                count_by_eid[rr["person_entity_id"]] += int(rr["n"])
            elif rr["person_name"]:
                count_by_name[rr["person_name"]] += int(rr["n"])
        for it in person_items:
            it["related_contracts_count"] = count_by_eid.get(it["entity_id"], 0) + (
                count_by_name.get(it["person_name"], 0) if it.get("person_name") else 0
            )

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "catalog_revision": current_catalog_revision(connection) if revision is None else int(revision),
    }


def get_entity_pages(connection, entity_id: str, *, page: int = 1, page_size: int = 50, include_text: bool = False) -> dict:
    """Lazy-load member documents & pages for a single archive entity."""
    page = max(1, int(page))
    page_size = max(1, min(200, int(page_size)))
    offset = (page - 1) * page_size
    entity = connection.execute(
        "SELECT entity_id, group_key, category, title, status, page_count FROM archive_entities WHERE entity_id = %s AND to_rev IS NULL",
        (entity_id,),
    ).fetchone()
    if entity is None:
        return {"entity": None, "items": [], "sub_items": [], "total": 0, "page": page, "page_size": page_size, "has_more": False}

    text_cols = ", p.native_text, o.cleaned_text AS ocr_text" if include_text else ", (char_length(p.native_text) > 0) AS has_native_text, (o.image_sha256 IS NOT NULL) AS has_ocr_text"
    rows = connection.execute(
        f"""SELECT p.page_id, p.document_id, p.material_id, p.material_version, p.page_no,
                   p.page_role, p.image_sha256, p.width, p.height, p.status,
                   d.original_filename, d.file_format, d.sha256 AS document_sha256,
                   d.size_bytes, d.page_count AS document_page_count, d.doc_purpose
                   {text_cols}
              FROM archive_pages p
              JOIN archive_documents d ON d.document_id = p.document_id
              LEFT JOIN archive_page_ocr o ON o.image_sha256 = p.image_sha256
             WHERE p.entity_id = %s
             ORDER BY d.original_filename ASC, p.page_no ASC, p.page_id ASC
             LIMIT %s OFFSET %s""",
        (entity_id, page_size + 1, offset),
    ).fetchall()
    has_more = len(rows) > page_size
    total = int(connection.execute("SELECT count(*) AS n FROM archive_pages WHERE entity_id = %s", (entity_id,)).fetchone()["n"])
    sub_items = connection.execute(
        """SELECT sub_item_id, position, discipline_tag, title_or_summary, amount_wan,
                  key_params, source_pages, source_quote
             FROM contract_sub_items
            WHERE entity_id = %s AND to_rev IS NULL
            ORDER BY position ASC""",
        (entity_id,),
    ).fetchall()
    for si in sub_items:
        if si.get("amount_wan") is not None:
            si["amount_wan"] = float(si["amount_wan"])
    return {
        "entity": dict(entity),
        "items": [dict(r) for r in rows[:page_size]],
        "sub_items": [dict(r) for r in sub_items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
    }


def search_similar_target_groups(connection, queries: list[str], *, limit: int = 20) -> tuple[list[dict], int]:
    """Return up to `limit` similar active groups for intake draft dropdowns without loading all 10k."""
    total = int(connection.execute(
        "SELECT count(*) AS n FROM archive_entities WHERE to_rev IS NULL AND status = 'active' AND group_key IS NOT NULL"
    ).fetchone()["n"])
    if total <= 50:
        rows = connection.execute(
            """SELECT category, group_key, title AS group_title
                 FROM archive_entities
                WHERE to_rev IS NULL AND status = 'active' AND group_key IS NOT NULL
                ORDER BY category, title, group_key""",
        ).fetchall()
        return [dict(r) for r in rows], total

    cleaned = [_norm(q)[:80] for q in queries if _norm(q)]
    selected: dict[tuple[str, str], dict] = {}
    for q in cleaned[:10]:
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        hits = connection.execute(
            """SELECT category, group_key, title AS group_title
                 FROM archive_entities
                WHERE to_rev IS NULL AND status = 'active' AND group_key IS NOT NULL
                  AND (title ILIKE %s ESCAPE '\\' OR person_name = %s)
                ORDER BY updated_at DESC LIMIT %s""",
            (f"%{esc}%", q, limit),
        ).fetchall()
        for h in hits:
            selected[(h["category"], h["group_key"])] = dict(h)
            if len(selected) >= limit:
                break
        if len(selected) >= limit:
            break
    if len(selected) < limit:
        recent = connection.execute(
            """SELECT category, group_key, title AS group_title
                 FROM archive_entities
                WHERE to_rev IS NULL AND status = 'active' AND group_key IS NOT NULL
                ORDER BY updated_at DESC LIMIT %s""",
            (limit,),
        ).fetchall()
        for h in recent:
            selected.setdefault((h["category"], h["group_key"]), dict(h))
            if len(selected) >= limit:
                break
    return sorted(selected.values(), key=lambda g: (g["category"], g["group_title"], g["group_key"])), total


# ---------------------------------------------------------------------------
# O(1) Light snapshots & cited evidence locks
# ---------------------------------------------------------------------------

def freeze_run_archive_revision(
    connection,
    *,
    project_id: str,
    run_id: str,
    profile_revision: int,
    snapshot_mode: str = "light",
    frozen_catalog_revision: int | None = None,
    entity_count: int | None = None,
) -> dict:
    rev = current_catalog_revision(connection) if frozen_catalog_revision is None else int(frozen_catalog_revision)
    if entity_count is None:
        entity_count = int(connection.execute(
            "SELECT count(*) AS n FROM archive_entities WHERE to_rev IS NULL AND status = 'active'"
        ).fetchone()["n"])
    connection.execute(
        """INSERT INTO run_archive_revisions
           (run_id, project_id, frozen_catalog_revision, profile_revision, snapshot_mode, entity_count)
           VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT (run_id) DO NOTHING""",
        (run_id, project_id, rev, int(profile_revision), snapshot_mode, int(entity_count)),
    )
    return {
        "run_id": run_id,
        "frozen_catalog_revision": rev,
        "profile_revision": int(profile_revision),
        "snapshot_mode": snapshot_mode,
        "entity_count": int(entity_count),
    }


def record_cited_evidence(
    connection,
    *,
    run_id: str,
    entity_id: str,
    sha256_hex: str,
    usage_role: str = "cited",
    material_id: str | None = None,
    material_version: int | None = None,
    artifact_id: str | None = None,
    page_no: int | None = None,
) -> None:
    connection.execute(
        """INSERT INTO run_cited_evidences
           (run_id, entity_id, material_id, material_version, artifact_id, sha256, usage_role, page_no)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (run_id, entity_id, sha256, usage_role) DO NOTHING""",
        (run_id, entity_id, material_id, material_version, artifact_id, sha256_hex, usage_role, page_no),
    )


# ---------------------------------------------------------------------------
# Incremental outbox worker helper & offline integrity audit
# ---------------------------------------------------------------------------

def drain_archive_index_outbox(
    connection,
    *,
    library=None,
    limit: int = 100,
    embedder=None,
    retry_deferred: bool = True,
    retry_failed: bool = False,
    max_attempts: int = 5,
) -> dict[str, int]:
    """Claim pending (and bounded retryable deferred/failed) outbox entries with SKIP LOCKED."""
    from .archive_index import sync_scoped_archive_embeddings

    cap_attempts = max(1, int(max_attempts))
    if retry_failed:
        predicate = "(status = 'pending' OR (status = 'failed' AND attempts < %s))"
        claim_params: tuple[object, ...] = (cap_attempts, max(1, int(limit)))
    elif retry_deferred:
        predicate = (
            "(status = 'pending' OR "
            "(status = 'failed' AND last_error = 'DASHSCOPE_DEFERRED' AND attempts < %s))"
        )
        claim_params = (cap_attempts, max(1, int(limit)))
    else:
        predicate = "status = 'pending'"
        claim_params = (max(1, int(limit)),)

    claimed = connection.execute(
        f"""WITH picked AS (
               SELECT outbox_id, entity_id
                 FROM archive_index_outbox
                WHERE {predicate}
                ORDER BY outbox_id ASC
                LIMIT %s
                FOR UPDATE SKIP LOCKED
           )
           UPDATE archive_index_outbox o
              SET status = 'processing', attempts = o.attempts + 1
             FROM picked
            WHERE o.outbox_id = picked.outbox_id
        RETURNING o.outbox_id, o.entity_id""",
        claim_params,
    ).fetchall()
    if not claimed:
        return {"claimed": 0, "done": 0, "failed": 0, "deferred": 0, "encoded": 0, "removed": 0}

    targets: list[tuple[str | None, str | None, str | None]] = []
    for item in claimed:
        eid = item["entity_id"]
        if eid.startswith("library-single-"):
            targets.append((None, None, eid[len("library-single-"):]))
        elif eid.startswith("library-group-"):
            rest = eid[len("library-group-"):]
            matched_cat = None
            for cat in ("business_license", "qualification_certificate", "personnel_social_security",
                        "performance_contract", "financial_audit", "technical_reference", "other"):
                if rest.startswith(cat + "-"):
                    matched_cat = cat
                    targets.append((cat, rest[len(cat) + 1:], None))
                    break
            if matched_cat is None:
                targets.append((None, None, None))
    outbox_ids = [item["outbox_id"] for item in claimed]
    claimed_eids = [item["entity_id"] for item in claimed]
    try:
        res = sync_scoped_archive_embeddings(
            connection, targets, library=library, embedder=embedder, mark_outbox_done=False
        )
        hv_ok = True
        hv_encoded = 0
        if library is not None and embedder is None:
            from .archive_retrieval import sync_hybrid_multi_vectors_best_effort

            hv = sync_hybrid_multi_vectors_best_effort(connection, library, claimed_eids)
            hv_ok = bool(hv.get("dashscope_ok", True))
            hv_encoded = int(hv.get("dashscope_encoded", 0))
        if hv_ok:
            connection.execute(
                "UPDATE archive_index_outbox SET status = 'done', processed_at = clock_timestamp(), last_error = NULL WHERE outbox_id = ANY(%s)",
                (outbox_ids,),
            )
            return {
                "claimed": len(claimed),
                "done": len(claimed),
                "failed": 0,
                "deferred": 0,
                "encoded": int(res.get("encoded", 0)) + hv_encoded,
                "removed": int(res.get("removed", 0)),
            }
        connection.execute(
            "UPDATE archive_index_outbox SET status = 'failed', last_error = 'DASHSCOPE_DEFERRED' WHERE outbox_id = ANY(%s)",
            (outbox_ids,),
        )
        return {
            "claimed": len(claimed),
            "done": 0,
            "failed": len(claimed),
            "deferred": len(claimed),
            "encoded": int(res.get("encoded", 0)),
            "removed": int(res.get("removed", 0)),
        }
    except Exception as exc:
        connection.execute(
            "UPDATE archive_index_outbox SET status = 'failed', last_error = %s WHERE outbox_id = ANY(%s)",
            (f"{type(exc).__name__}: {exc}"[:400], outbox_ids),
        )
        return {"claimed": len(claimed), "done": 0, "failed": len(claimed), "deferred": 0, "encoded": 0, "removed": 0}


def audit_archive_integrity(library, *, limit: int | None = None, batch_size: int = 200) -> dict:
    """Standalone low-priority full SHA-256 disk integrity patrol for active archive artifacts."""
    checked = 0
    ok = 0
    missing: list[dict] = []
    corrupted: list[dict] = []
    last_id = ""
    while True:
        take = batch_size if limit is None else min(batch_size, max(0, limit - checked))
        if take <= 0:
            break
        with library.db._transaction() as conn:
            rows = conn.execute(
                """SELECT artifact_id, path, sha256, size_bytes
                     FROM artifacts
                    WHERE kind = 'public_material' AND artifact_id > %s
                    ORDER BY artifact_id ASC LIMIT %s""",
                (last_id, take),
            ).fetchall()
        if not rows:
            break
        for row in rows:
            last_id = row["artifact_id"]
            checked += 1
            try:
                path = library.store.resolve(row["path"])
                if not path.is_file():
                    missing.append({"artifact_id": row["artifact_id"], "path": row["path"]})
                    continue
                h = hashlib.sha256()
                total = 0
                with path.open("rb") as fh:
                    while chunk := fh.read(262_144):
                        h.update(chunk)
                        total += len(chunk)
                if total != row["size_bytes"] or h.hexdigest() != row["sha256"]:
                    corrupted.append({"artifact_id": row["artifact_id"], "path": row["path"], "expected_sha256": row["sha256"]})
                else:
                    ok += 1
            except Exception as exc:
                corrupted.append({"artifact_id": row["artifact_id"], "path": row["path"], "error": type(exc).__name__})
    return {"checked": checked, "ok": ok, "missing": missing, "corrupted": corrupted}


def replace_contract_sub_items(
    connection,
    entity_id: str,
    sub_items: list[dict],
) -> dict:
    """SCD Type 2 manual replace of a `performance_contract` entity's `contract_sub_items`.

    Advances `company_archive_catalog_version` so historical `frozen_catalog_revision` snapshots
    remain 100% immutable, and enqueues an outbox record for incremental multi-vector sync.
    """
    from .db import NotFound

    ent = connection.execute(
        """SELECT entity_id, category, group_key, title
             FROM archive_entities
            WHERE entity_id = %s AND to_rev IS NULL""",
        (entity_id,),
    ).fetchone()
    if ent is None or ent["category"] != "performance_contract":
        raise NotFound("Performance contract entity not found.")

    rev = bump_catalog_revision(connection)
    count = upsert_contract_sub_items(connection, entity_id, sub_items, revision=rev)
    enqueue_entity_outbox(connection, entity_id, reason="sub_items_updated", revision=rev)

    rows = connection.execute(
        """SELECT sub_item_id, position, discipline_tag, title_or_summary,
                  amount_wan::float8 AS amount_wan, key_params, source_pages, source_quote
             FROM contract_sub_items
            WHERE entity_id = %s AND to_rev IS NULL
            ORDER BY position ASC""",
        (entity_id,),
    ).fetchall()
    return {
        "entity_id": entity_id,
        "group_key": ent["group_key"],
        "title": ent["title"],
        "revision": rev,
        "count": count,
        "sub_items": [dict(r) for r in rows],
    }


def _merge_date_intervals(intervals: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Merge overlapping or contiguous `[start, end_inclusive]` date ranges."""
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda pair: (pair[0], pair[1]))
    merged: list[list[date]] = [[ordered[0][0], ordered[0][1]]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1] + timedelta(days=1):
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(a, b) for a, b in merged]


def personnel_compliance_alerts(
    connection,
    *,
    window_days: int = 90,
    ss_stale_days: int = 60,
    today: date | None = None,
    include_resigned: bool = False,
) -> dict:
    """Compute certificate expiry (expired / 30 / 60 / 90d) and social-security gap/stale/missing alerts."""
    ref_day = today or date.today()
    win = max(1, min(365, int(window_days)))
    stale_cap = max(1, min(365, int(ss_stale_days)))
    cutoff = ref_day + timedelta(days=win)

    emp_clause = "" if include_resigned else "AND COALESCE(employment_status, 'unknown') <> 'resigned'"
    people = connection.execute(
        f"""SELECT entity_id, group_key, title, person_name, employment_status, dispatch_status,
                   evidence_flags_mask, missing_flags, structured_facts, valid_through
              FROM archive_entities
             WHERE to_rev IS NULL AND status = 'active'
               AND category = 'personnel_social_security'
               {emp_clause}
             ORDER BY COALESCE(person_name, title) ASC, entity_id ASC"""
    ).fetchall()

    eids = [p["entity_id"] for p in people]
    by_eid = {p["entity_id"]: p for p in people}

    cert_rows = (
        connection.execute(
            """SELECT cert_id, entity_id, person_name, cert_name, cert_level, major, cert_no,
                      valid_from, valid_through, source_material_id, source_pages
                 FROM personnel_certificates
                WHERE is_active AND entity_id = ANY(%s) AND valid_through IS NOT NULL
                  AND valid_through <= %s
                ORDER BY valid_through ASC, cert_name ASC""",
            (eids, cutoff),
        ).fetchall()
        if eids
        else []
    )
    ss_rows = (
        connection.execute(
            """SELECT record_id, entity_id, employer_name, coverage_range, period_label,
                      source_material_id, lower(coverage_range) AS start_d, upper(coverage_range) AS end_d,
                      lower_inc(coverage_range) AS lo_inc, upper_inc(coverage_range) AS hi_inc
                 FROM personnel_social_security
                WHERE is_active AND entity_id = ANY(%s)
                ORDER BY entity_id ASC, lower(coverage_range) ASC""",
            (eids,),
        ).fetchall()
        if eids
        else []
    )

    cert_alerts: list[dict] = []
    seen_cert_dates: set[tuple[str, date]] = set()
    expired_certs = exp_30 = exp_60 = exp_90 = 0
    flagged_people: set[str] = set()

    def _bucket(days_rem: int) -> str:
        nonlocal expired_certs, exp_30, exp_60, exp_90
        if days_rem < 0:
            expired_certs += 1
            return "expired"
        if days_rem <= 30:
            exp_30 += 1
            return "expiring_30"
        if days_rem <= 60:
            exp_60 += 1
            return "expiring_60"
        exp_90 += 1
        return "expiring_90"

    for c in cert_rows:
        ent = by_eid.get(c["entity_id"])
        if ent is None:
            continue
        vt: date = c["valid_through"]
        days_rem = (vt - ref_day).days
        seen_cert_dates.add((c["entity_id"], vt))
        flagged_people.add(c["entity_id"])
        cert_alerts.append({
            "entity_id": c["entity_id"],
            "group_key": ent["group_key"],
            "person_name": ent["person_name"] or c["person_name"] or ent["title"],
            "employment_status": ent["employment_status"] or "unknown",
            "cert_id": c["cert_id"],
            "cert_name": c["cert_name"],
            "cert_level": c["cert_level"],
            "cert_no": c["cert_no"],
            "valid_through": vt.isoformat(),
            "days_remaining": days_rem,
            "severity": _bucket(days_rem),
            "source_material_id": c["source_material_id"],
        })

    # Fallback: include entity-level `valid_through` when no individual cert row already captured that date
    for ent in people:
        vt = ent["valid_through"]
        if vt is not None and vt <= cutoff and (ent["entity_id"], vt) not in seen_cert_dates:
            days_rem = (vt - ref_day).days
            flagged_people.add(ent["entity_id"])
            cert_alerts.append({
                "entity_id": ent["entity_id"],
                "group_key": ent["group_key"],
                "person_name": ent["person_name"] or ent["title"],
                "employment_status": ent["employment_status"] or "unknown",
                "cert_id": None,
                "cert_name": "人员主档有效期",
                "cert_level": None,
                "cert_no": None,
                "valid_through": vt.isoformat(),
                "days_remaining": days_rem,
                "severity": _bucket(days_rem),
                "source_material_id": None,
            })

    cert_alerts.sort(key=lambda x: (x["days_remaining"], x["person_name"], x["cert_name"]))

    ss_by_eid: dict[str, list[dict]] = defaultdict(list)
    for r in ss_rows:
        ss_by_eid[r["entity_id"]].append(r)

    ss_alerts: list[dict] = []
    ss_gap_count = ss_stale_count = ss_missing_count = ss_unrecorded_count = 0

    for ent in people:
        eid = ent["entity_id"]
        pname = ent["person_name"] or ent["title"]
        recs = ss_by_eid.get(eid) or []
        if recs:
            intervals: list[tuple[date, date]] = []
            for r in recs:
                s = r["start_d"]
                e = r["end_d"]
                if s is None or e is None:
                    continue
                if not r["lo_inc"]:
                    s = s + timedelta(days=1)
                if not r["hi_inc"]:
                    e = e - timedelta(days=1)
                if e >= s:
                    intervals.append((s, e))
            merged = _merge_date_intervals(intervals)
            for idx in range(len(merged) - 1):
                prev_end = merged[idx][1]
                next_start = merged[idx + 1][0]
                gap_start = prev_end + timedelta(days=1)
                gap_end = next_start - timedelta(days=1)
                gap_days = (gap_end - gap_start).days + 1
                if gap_days >= 1:
                    ss_gap_count += 1
                    flagged_people.add(eid)
                    ss_alerts.append({
                        "entity_id": eid,
                        "group_key": ent["group_key"],
                        "person_name": pname,
                        "kind": "gap",
                        "severity": "high",
                        "gap_from": gap_start.isoformat(),
                        "gap_to": gap_end.isoformat(),
                        "gap_days": gap_days,
                        "detail": f"社保断档 {gap_days} 天（{gap_start.isoformat()} 至 {gap_end.isoformat()}）",
                        "latest_end": merged[-1][1].isoformat(),
                        "source_material_id": recs[-1]["source_material_id"],
                    })
            if merged:
                latest_end = merged[-1][1]
                days_since = (ref_day - latest_end).days
                if days_since > stale_cap:
                    ss_stale_count += 1
                    flagged_people.add(eid)
                    ss_alerts.append({
                        "entity_id": eid,
                        "group_key": ent["group_key"],
                        "person_name": pname,
                        "kind": "stale",
                        "severity": "warning",
                        "days_since_end": days_since,
                        "latest_end": latest_end.isoformat(),
                        "detail": f"最近社保记录截至 {latest_end.isoformat()}（已距今 {days_since} 天，请补充近月证明）",
                        "source_material_id": recs[-1]["source_material_id"],
                    })
        else:
            missing_set = set(ent["missing_flags"] or ())
            sf = ent["structured_facts"] if isinstance(ent["structured_facts"], dict) else {}
            has_ss_flag = bool(ent["evidence_flags_mask"] & FLAG_SOCIAL_SECURITY) or as_truthy_bool(
                sf.get("has_social_security")
            )
            if "social_security" in missing_set or sf.get("has_social_security") is False:
                ss_missing_count += 1
                flagged_people.add(eid)
                ss_alerts.append({
                    "entity_id": eid,
                    "group_key": ent["group_key"],
                    "person_name": pname,
                    "kind": "missing",
                    "severity": "high",
                    "detail": "明确缺少社保证明或标注断缴",
                    "latest_end": None,
                    "source_material_id": None,
                })
            elif not has_ss_flag:
                ss_unrecorded_count += 1
                flagged_people.add(eid)
                ss_alerts.append({
                    "entity_id": eid,
                    "group_key": ent["group_key"],
                    "person_name": pname,
                    "kind": "unrecorded",
                    "severity": "info",
                    "detail": "档案未登记社保证明时段，请核对原件",
                    "latest_end": None,
                    "source_material_id": None,
                })

    kind_order = {"gap": 0, "missing": 1, "stale": 2, "unrecorded": 3}
    ss_alerts.sort(key=lambda x: (kind_order.get(x["kind"], 9), x["person_name"]))

    return {
        "as_of": ref_day.isoformat(),
        "window_days": win,
        "ss_stale_days": stale_cap,
        "summary": {
            "total_personnel": len(people),
            "flagged_personnel": len(flagged_people),
            "healthy_personnel": max(0, len(people) - len(flagged_people)),
            "expired_certs": expired_certs,
            "expiring_30": exp_30,
            "expiring_60": exp_60,
            "expiring_90": exp_90,
            "ss_gap_count": ss_gap_count,
            "ss_stale_count": ss_stale_count,
            "ss_missing_count": ss_missing_count,
            "ss_unrecorded_count": ss_unrecorded_count,
        },
        "cert_alerts": cert_alerts,
        "social_security_alerts": ss_alerts,
    }


def entity_facets(connection, *, hot_since_year: int = 2023) -> dict:
    """Fast O(index) server-side category, tier, verification, and missing-flag counts for large archives."""
    cat_rows = connection.execute(
        """SELECT category, status, count(*)::int AS n
             FROM archive_entities
            WHERE to_rev IS NULL
            GROUP BY category, status"""
    ).fetchall()
    by_category: dict[str, dict[str, int]] = {}
    totals = {"total": 0, "active": 0, "pending_review": 0, "inactive": 0}
    for r in cat_rows:
        cat = r["category"]
        st = r["status"]
        n = int(r["n"])
        bucket = by_category.setdefault(cat, {"total": 0, "active": 0, "pending_review": 0, "inactive": 0})
        bucket["total"] += n
        if st in bucket:
            bucket[st] += n
        totals["total"] += n
        if st in totals:
            totals[st] += n

    ver_rows = connection.execute(
        """SELECT verification_status, count(*)::int AS n
             FROM archive_entities
            WHERE to_rev IS NULL AND status = 'active'
            GROUP BY verification_status"""
    ).fetchall()
    by_verification = {r["verification_status"]: int(r["n"]) for r in ver_rows}

    tier_row = connection.execute(
        """SELECT
               count(*) FILTER (WHERE sign_year >= %s)::int AS hot,
               count(*) FILTER (WHERE sign_year IS NOT NULL AND sign_year < %s)::int AS cold,
               count(*) FILTER (WHERE sign_year IS NULL)::int AS unknown_year
             FROM archive_entities
            WHERE to_rev IS NULL AND category = 'performance_contract' AND status = 'active'""",
        (int(hot_since_year), int(hot_since_year)),
    ).fetchone()

    missing_rows = connection.execute(
        """SELECT flag, count(*)::int AS n
             FROM archive_entities, unnest(missing_flags) AS flag
            WHERE to_rev IS NULL AND status = 'active'
            GROUP BY flag
            ORDER BY n DESC, flag ASC"""
    ).fetchall()
    missing_counts = {r["flag"]: int(r["n"]) for r in missing_rows}

    disc_rows = connection.execute(
        """SELECT tag, count(*)::int AS n
             FROM archive_entities, unnest(discipline_tags) AS tag
            WHERE to_rev IS NULL AND status = 'active' AND category = 'performance_contract'
            GROUP BY tag
            ORDER BY n DESC, tag ASC
            LIMIT 24"""
    ).fetchall()
    discipline_counts = [{"tag": r["tag"], "count": int(r["n"])} for r in disc_rows]

    pending_binding_row = connection.execute(
        """SELECT count(DISTINCT cpr.contract_entity_id)::int AS n
             FROM contract_personnel_roles cpr
             JOIN archive_entities e
               ON e.entity_id = cpr.contract_entity_id
              AND e.to_rev IS NULL
              AND e.status = 'active'
            WHERE cpr.binding_status IN ('ambiguous', 'unlinked')"""
    ).fetchone()

    return {
        "totals": totals,
        "by_category": by_category,
        "by_verification_status": by_verification,
        "performance_tiers": {
            "hot_since_year": int(hot_since_year),
            "hot": int(tier_row["hot"]) if tier_row else 0,
            "cold": int(tier_row["cold"]) if tier_row else 0,
            "unknown_year": int(tier_row["unknown_year"]) if tier_row else 0,
        },
        "missing_counts": missing_counts,
        "discipline_counts": discipline_counts,
        "pending_personnel_binding_contracts": int(pending_binding_row["n"]) if pending_binding_row else 0,
        "catalog_revision": current_catalog_revision(connection),
    }


def update_entity_pdf_page_roles(
    connection,
    *,
    library,
    entity_id: str,
    document_id: str,
    page_roles: list[dict],
    actor_id: str,
) -> dict:
    """Persist per-page key role tags on a lazy PDF document and refresh entity flags/selection."""
    from .db import NotFound
    from .library_m3 import MaterialSelection, MaterialWrite

    ent = connection.execute(
        """SELECT entity_id, category, group_key, title
             FROM archive_entities
            WHERE entity_id = %s AND to_rev IS NULL""",
        (entity_id,),
    ).fetchone()
    if ent is None:
        raise NotFound("Archive entity not found.")

    doc = connection.execute(
        """SELECT document_id, entity_id, material_id, material_version, file_format, page_count
             FROM archive_documents
            WHERE entity_id = %s AND document_id = %s""",
        (entity_id, document_id),
    ).fetchone()
    if doc is None:
        raise NotFound("Archive document not found.")

    max_page = int(doc["page_count"] or 1)
    updated_count = 0
    for item in page_roles:
        pno = int(item["page_no"])
        if not (1 <= pno <= max_page):
            raise ValueError(f"页码 {pno} 超出文档范围 1..{max_page}。")
        role = _norm(item.get("page_role"))[:80]
        cur = connection.execute(
            """UPDATE archive_pages
                  SET page_role = %s, updated_at = clock_timestamp()
                WHERE entity_id = %s AND document_id = %s AND page_no = %s""",
            (role, entity_id, document_id, pno),
        )
        if cur.rowcount == 0:
            connection.execute(
                """INSERT INTO archive_pages (
                       page_id, document_id, entity_id, material_id, material_version,
                       page_no, page_role, native_text, status, updated_at
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,'','active',clock_timestamp())""",
                (f"{document_id}:p{pno:05d}", document_id, entity_id, doc["material_id"],
                 doc["material_version"], pno, role),
            )
        updated_count += 1

    # Inspect all tagged pages on this PDF; only core bidding roles enter selection.pages
    tagged_rows = connection.execute(
        """SELECT page_no, page_role FROM archive_pages
            WHERE entity_id = %s AND document_id = %s AND page_role <> ''
            ORDER BY page_no ASC""",
        (entity_id, document_id),
    ).fetchall()
    core_rows = [r for r in tagged_rows if not is_auxiliary_page_role(r["page_role"])]
    key_pages = [int(r["page_no"]) for r in core_rows]
    tagged_blob = "、".join(r["page_role"] for r in core_rows)

    # Sync backing material's selection.pages & evidence boolean flags when material_id is bound
    if doc["material_id"]:
        previous = library._material(connection, doc["material_id"])
        values = {key: previous[key] for key in MaterialWrite.model_fields if key in previous}
        facts = dict(values.get("structured_facts") or {})
        if any(k in tagged_blob for k in ("签章", "盖章", "签署")):
            facts["has_contract_stamp"] = True
        if "发票" in tagged_blob:
            facts["has_invoice"] = True
        if any(k in tagged_blob for k in ("验收", "竣工", "完工", "用户评价")):
            facts["has_acceptance"] = True
        if any(k in tagged_blob for k in ("中标通知", "成交通知")):
            facts["has_award_notice"] = True
        values["structured_facts"] = facts
        if doc["file_format"] == "pdf":
            prev_sel = previous["selection"] or {}
            values["selection"] = (
                MaterialSelection(
                    pages=key_pages[:100],
                    package_parts=list(prev_sel.get("package_parts") or []),
                    crop_box_normalized=prev_sel.get("crop_box_normalized"),
                    rotate_clockwise=prev_sel.get("rotate_clockwise") or 0,
                )
                if key_pages
                else None
            )
        model = MaterialWrite.model_validate(values)
        new_ver = previous["version"] + 1
        provenance = dict(previous["source_metadata"] or {})
        provenance["pdf_key_pages"] = [
            {"page_no": int(r["page_no"]), "page_role": r["page_role"]} for r in tagged_rows
        ]
        library._insert_material(
            connection, actor_id, previous["material_id"], new_ver, previous["artifact_id"],
            model, previous["filename"], previous["format"], provenance,
        )

    rev = bump_catalog_revision(connection)
    sync_entity_from_materials(
        connection,
        category=ent["category"],
        group_key=ent["group_key"],
        material_id=None if ent["group_key"] else doc["material_id"],
        actor_id=actor_id,
        store=library.store,
        reason="pdf_page_roles_updated",
        enqueue_outbox=True,
    )
    updated_ent = connection.execute(
        """SELECT entity_id, group_key, category, sub_type, title, status, verification_status,
                  summary_text, contract_code, client_name, sign_year, amount_wan, person_name,
                  employment_status, dispatch_status, discipline_tags, structured_facts,
                  evidence_flags_mask, missing_flags, page_count, valid_from, valid_through,
                  from_rev, to_rev, updated_at
             FROM archive_entities
            WHERE entity_id = %s AND to_rev IS NULL""",
        (entity_id,),
    ).fetchone()
    pages_payload = get_entity_pages(connection, entity_id, page=1, page_size=200)
    return {
        "entity": _entity_row_view(updated_ent) if updated_ent else None,
        "updated_pages": updated_count,
        "key_pages": key_pages,
        "revision": rev,
        "pages": pages_payload["items"],
    }
