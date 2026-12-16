"""Intranet PaddleOCR adapter, 4-layer quality/consistency risk audit, and sensitive text redactor.

Used exclusively for Company Archive maintenance (Scheme A):
- All original scan images stay inside the company LAN (`COMPANY_BID_INTRANET_OCR_URL`, e.g.
  `http://192.168.1.91:9000`).
- Zero automatic fallback to cloud DeepSeek OCR: failures remain explicit and visible.
- Isolated SHA-256 disk + PostgreSQL cache (`mode='intranet_paddle'`), never overwriting or
  masquerading as official DeepSeek OCR (`mode IN ('deepseek', 'tender_reuse')`).
- Multi-signal risk detection catches silent high-confidence PaddleOCR pitfalls (red-seal text
  merges, flattened multi-column tables, Chinese uppercase vs Arabic amount mismatches, and
  invoice net + tax != gross arithmetic mismatches) and routes affected pages to human review.
- Deterministic sensitive-data redactor masks personal ID cards, bank account numbers, and
  mobile phone numbers before extracted text is sent to DeepSeek Flash for card assembly.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from ..archive_fact_verifier import parse_chinese_money_yuan
from ..storage import atomic_json, digest

_LOGGER = logging.getLogger(__name__)

INTRANET_OCR_SCHEMA = "archive.intranet-paddle-ocr.v1"
DEFAULT_TIMEOUT_SECONDS = 60.0
PAGE_AVG_SCORE_THRESHOLD = 0.85
LINE_SCORE_THRESHOLD = 0.85
CRITICAL_LINE_SCORE_THRESHOLD = 0.88

_CRITICAL_LINE_RE = re.compile(
    r"(?:[¥￥]|万元|元整|人民币|合同价|合同金额|总价|价税合计|税额|不含税|合同编号|"
    r"HT[-_ ]?\d{2,4}|20\d{2}\s*[年./-]\s*\d{1,2}|大写|小写|项目经理|项目负责人|签订日期)",
    re.I,
)
_STAMP_GARBLE_RE = re.compile(
    r"(?:盖章|签章|公章)[^）)\n]{0,6}(?:合同专|专用章|有限公司|股份)|"
    r"（[^）\n]{1,6}(?:合同专|专用章)",
)
_ARABIC_MONEY_EXPLICIT_RE = re.compile(
    r"(?:(?:[¥￥]|RMB\s*)(?<![A-Za-z0-9])(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d{1,4}))?\s*(万元|万|元)?|"
    r"(?<![A-Za-z0-9])(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d{1,4}))?\s*(万元|万|元)(?![A-Za-z0-9])|"
    r"(?:小写|价税合计|不含税金额|税额|合同价款|合同金额|总价)[^0-9\n]{0,12}(?<![A-Za-z0-9])(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d{1,4}))?\s*(万元|万|元)?)",
    re.I,
)
_INVOICE_TOTAL_RE = re.compile(
    r"(?:价税合计|小写)[^0-9\n]{0,16}[¥￥]?\s*(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d{1,2}))?",
    re.I,
)
_INVOICE_TAX_RE = re.compile(
    r"(?:税\s*额)[^0-9\n]{0,10}[¥￥]?\s*(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d{1,2}))?",
    re.I,
)
_INVOICE_NET_RE = re.compile(
    r"(?:不含税金额|合\s*计\s*金额|金额（不含税）)[^0-9\n]{0,10}[¥￥]?\s*(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d{1,2}))?",
    re.I,
)

# Sensitive-data redaction patterns (never touch contract codes, dates, amounts, or 20-digit invoice numbers)
_ID_CARD_RE = re.compile(
    r"(?<!\d)([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"
)
_BANK_ACCOUNT_RE = re.compile(
    r"((?:银行账号|开户账号|收款账号|基本户账号|账\s*号|帐\s*号)\s*[:：|｜]?\s*)(\d[\d\s-]{10,28}\d)"
)
_LABELED_PHONE_RE = re.compile(
    r"((?:手机|电话|联系电话|联系方式|移动电话|Tel|Phone)\s*[:：]?\s*)(1[3-9]\d[\d -]{8,10}\d)(?!\d)",
    re.I,
)
_BARE_MOBILE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")


def _norm(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def intranet_ocr_url() -> str:
    """Return configured server-side intranet PaddleOCR base URL (or empty string if disabled)."""
    raw = os.environ.get("COMPANY_BID_INTRANET_OCR_URL", "").strip().rstrip("/")
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


def check_intranet_ocr_health(base_url: str | None = None, *, timeout: float = 3.0) -> dict:
    """Probe GET /health on the configured intranet PaddleOCR service."""
    url = (base_url or intranet_ocr_url()).strip().rstrip("/")
    if not url:
        return {
            "configured": False,
            "ok": False,
            "url": "",
            "device": "",
            "engine": "",
            "model": "",
            "error": "未配置内网 OCR 地址",
        }
    try:
        req = urllib.request.Request(f"{url}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
            ok = resp.status == 200 and str(body.get("status", "")).lower() == "ok"
            return {
                "configured": True,
                "ok": ok,
                "url": url,
                "device": str(body.get("device") or ""),
                "engine": str(body.get("engine") or ""),
                "model": str(body.get("model") or ""),
                "error": "" if ok else f"健康检查返回异常状态: {body}",
            }
    except Exception as exc:
        return {
            "configured": True,
            "ok": False,
            "url": url,
            "device": "",
            "engine": "",
            "model": "",
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
        }


def _cache_namespace(server_engine: str | None) -> str:
    tag = (server_engine or "").strip().lower()
    if tag == "pp_structure_v3":
        return "intranet_paddle_v3"
    return "intranet_paddle"


def _cache_dir(library, image_sha: str, *, server_engine: str | None = None) -> Path:
    ns = _cache_namespace(server_engine)
    return library.store.resolve(f"assistant-ocr/{ns}/{image_sha[:2]}/{image_sha}")


def _engine_fingerprint(base_url: str, *, server_engine: str | None = None) -> dict:
    tag = (server_engine or "").strip().lower() or "intranet_paddle"
    return {
        "schema_version": INTRANET_OCR_SCHEMA,
        "engine": tag,
        "endpoint": f"{base_url}/ocr",
        "local_only": True,
    }


def _persist_pg_intranet_cache(
    library,
    *,
    image_sha256: str,
    engine_fingerprint: dict,
    call_id: str,
    request_sha256: str,
    response_sha256: str,
    text_sha256: str,
    cleaned_text: str,
) -> None:
    db = getattr(library, "db", None)
    if db is None or not hasattr(db, "_transaction"):
        return
    try:
        from .archive_entities import record_verified_page_ocr

        with db._transaction() as conn:
            record_verified_page_ocr(
                conn,
                image_sha256=image_sha256,
                mode="intranet_paddle",
                engine_fingerprint=engine_fingerprint,
                call_id=call_id,
                request_sha256=request_sha256,
                response_sha256=response_sha256,
                text_sha256=text_sha256,
                cleaned_text=cleaned_text,
            )
    except Exception as exc:
        _LOGGER.debug("Intranet OCR PG cache write skipped: %s", type(exc).__name__)


def lookup_intranet_cache(
    library,
    image_sha: str,
    *,
    server_engine: str | None = None,
) -> dict | None:
    """Return cached intranet PaddleOCR result (including line scores) if verified on disk."""
    folder = _cache_dir(library, image_sha, server_engine=server_engine)
    path = folder / "success.json"
    if not path.is_file():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        if rec.get("image_sha256") != image_sha:
            return None
        text = str(rec.get("text") or "")
        if digest(text) != rec.get("text_sha256"):
            return None
        items = rec.get("items") if isinstance(rec.get("items"), list) else []
        return {
            "text": text,
            "items": items,
            "ocr_status": "cached",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": None,
            "called": 0,
        }
    except Exception:
        return None


def read_page_intranet(
    library,
    png_path: Path,
    image_sha: str,
    *,
    base_url: str | None = None,
    server_engine: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport=None,
) -> dict:
    """Read one PNG page via intranet PaddleOCR with SHA-256 caching and zero cloud fallback.

    `transport` is an optional injectable callable `(url, png_bytes, filename, timeout) -> (status, raw_bytes)`
    for deterministic unit tests.
    """
    url = (base_url or intranet_ocr_url()).strip().rstrip("/")
    cached = lookup_intranet_cache(library, image_sha, server_engine=server_engine)
    if cached is not None:
        return cached
    if not url:
        return {
            "text": "",
            "items": [],
            "ocr_status": "failed",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": "INTRANET_OCR_NOT_CONFIGURED",
            "called": 0,
        }

    png_bytes = png_path.read_bytes()
    if sha256(png_bytes).hexdigest() != image_sha:
        return {
            "text": "",
            "items": [],
            "ocr_status": "failed",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": "INTRANET_OCR_IMAGE_HASH_MISMATCH",
            "called": 0,
        }

    call_id = uuid4().hex
    endpoint = f"{url}/ocr"
    req_sha = sha256(png_bytes).hexdigest()

    try:
        if transport is not None:
            status_code, raw_bytes = transport(endpoint, png_bytes, png_path.name, timeout)
        else:
            boundary = f"----CompanyBidIntranetOCR{call_id[:12]}"
            body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{png_path.name}"\r\n'
                "Content-Type: image/png\r\n\r\n"
            ).encode("utf-8") + png_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status_code = int(resp.status)
                raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        return {
            "text": "",
            "items": [],
            "ocr_status": "failed",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": f"INTRANET_OCR_HTTP_{exc.code}",
            "called": 1,
        }
    except Exception as exc:
        _LOGGER.warning("Intranet OCR request failed (%s): %s", type(exc).__name__, str(exc)[:160])
        return {
            "text": "",
            "items": [],
            "ocr_status": "failed",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": "INTRANET_OCR_UNREACHABLE",
            "called": 1,
        }

    if status_code != 200:
        return {
            "text": "",
            "items": [],
            "ocr_status": "failed",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": f"INTRANET_OCR_HTTP_{status_code}",
            "called": 1,
        }

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
        pages = payload.get("pages") if isinstance(payload, dict) else None
        if isinstance(pages, list) and pages:
            page0 = pages[0] or {}
            text = str(page0.get("text") if page0.get("text") is not None else payload.get("text") or "")
            raw_items = page0.get("items") if isinstance(page0.get("items"), list) else []
        elif isinstance(payload, dict):
            text = str(payload.get("text") or "")
            raw_items = []
        else:
            raise ValueError("unexpected payload type")
    except Exception:
        return {
            "text": "",
            "items": [],
            "ocr_status": "failed",
            "ocr_engine": "intranet_paddle",
            "ocr_error_code": "INTRANET_OCR_RESPONSE_INVALID",
            "called": 1,
        }

    items: list[dict] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        t = str(it.get("text") or "").strip()
        try:
            sc = round(float(it.get("score")), 4)
        except (TypeError, ValueError):
            sc = 1.0
        if t:
            items.append({"text": t, "score": sc})

    text_clean = text.strip()
    text_sha = digest(text_clean)
    resp_sha = sha256(raw_bytes).hexdigest()
    resolved_engine = str(payload.get("engine") or server_engine or "").strip().lower() or None
    fp = _engine_fingerprint(url, server_engine=resolved_engine)
    folder = _cache_dir(library, image_sha, server_engine=resolved_engine)

    atomic_json(
        folder / "success.json",
        {
            "schema": INTRANET_OCR_SCHEMA,
            "engine": fp["engine"],
            "call_id": call_id,
            "image_sha256": image_sha,
            "endpoint": endpoint,
            "request_sha256": req_sha,
            "response_sha256": resp_sha,
            "text_sha256": text_sha,
            "text": text_clean,
            "items": items,
        },
    )
    _persist_pg_intranet_cache(
        library,
        image_sha256=image_sha,
        engine_fingerprint=fp,
        call_id=call_id,
        request_sha256=req_sha,
        response_sha256=resp_sha,
        text_sha256=text_sha,
        cleaned_text=text_clean,
    )
    return {
        "text": text_clean,
        "items": items,
        "ocr_status": "recognized",
        "ocr_engine": "intranet_paddle",
        "ocr_error_code": None,
        "called": 1,
    }


# ---------------------------------------------------------------------------
# 4-Layer Confidence, Table, Red-Seal & Mathematical Consistency Audit
# ---------------------------------------------------------------------------

def _parse_dec_pair(int_part: str, frac_part: str | None) -> Decimal | None:
    clean = int_part.replace(",", "").replace("，", "")
    raw = f"{clean}.{frac_part}" if frac_part else clean
    try:
        dec = Decimal(raw)
        return dec if dec.is_finite() else None
    except InvalidOperation:
        return None


def check_chinese_uppercase_vs_arabic_amount(text: str) -> list[dict]:
    """Compare Chinese financial uppercase yuan expressions against explicit Arabic money figures on the same page."""
    norm = _norm(text)
    upper_yuans = parse_chinese_money_yuan(norm)
    if not upper_yuans:
        return []
    arabic_yuans: list[Decimal] = []
    for m in _ARABIC_MONEY_EXPLICIT_RE.finditer(norm):
        int_p = m.group(1) or m.group(4) or m.group(7)
        frac_p = m.group(2) or m.group(5) or m.group(8)
        unit = (m.group(3) or m.group(6) or m.group(9) or "").strip()
        if not int_p:
            continue
        val = _parse_dec_pair(int_p, frac_p)
        if val is None or val <= 0:
            continue
        if unit in {"万元", "万"}:
            arabic_yuans.append(val * Decimal("10000"))
        else:
            arabic_yuans.append(val)
    if not arabic_yuans:
        return []
    mismatches: list[dict] = []
    for uy in upper_yuans:
        if uy < Decimal("100"):
            continue
        matched = any(abs(ay - uy) <= Decimal("0.10") for ay in arabic_yuans)
        if not matched:
            nearest = min(arabic_yuans, key=lambda ay: abs(ay - uy))
            mismatches.append({
                "kind": "uppercase_arabic_amount_mismatch",
                "uppercase_yuan": float(uy),
                "arabic_yuan": float(nearest),
                "message": f"大小写金额不一致（大写={uy}元 vs 小写={nearest}元）",
            })
    return mismatches


def check_invoice_arithmetic(text: str) -> list[dict]:
    """Verify invoice net + tax == total when all three figures appear on the page."""
    norm = _norm(text)
    if not any(k in norm for k in ("发票", "税额", "价税合计")):
        return []
    m_tot = _INVOICE_TOTAL_RE.search(norm)
    m_tax = _INVOICE_TAX_RE.search(norm)
    m_net = _INVOICE_NET_RE.search(norm)
    if not (m_tot and m_tax and m_net):
        return []
    tot = _parse_dec_pair(m_tot.group(1), m_tot.group(2))
    tax = _parse_dec_pair(m_tax.group(1), m_tax.group(2))
    net = _parse_dec_pair(m_net.group(1), m_net.group(2))
    if tot is None or tax is None or net is None:
        return []
    diff = abs((net + tax) - tot)
    if diff > Decimal("0.05"):
        return [{
            "kind": "invoice_math_mismatch",
            "net_yuan": float(net),
            "tax_yuan": float(tax),
            "total_yuan": float(tot),
            "message": f"发票勾稽异常（不含税{net} + 税额{tax} ≠ 价税合计{tot}）",
        }]
    return []


def analyze_intranet_page_quality(
    *,
    document_id: str,
    filename: str,
    page_no: int,
    text: str,
    items: list[dict] | None,
    has_red_seal: bool = False,
    page_tier: str = "core",
) -> dict:
    """Evaluate a single intranet-OCR page with high-precision risk signals.

    To keep review queues small and actionable at 3,000-contract scale:
    - Auxiliary pages (`目录页`, `通用/专用条款`, `技术规范/附件`, `空白/无字页`) do NOT raise
      contract-level review alarms unless explicit math mismatches occur.
    - Core bidding pages flag only true hard risks: very low confidence on core page/critical
      amount-or-date lines, red-seal text garble, or uppercase/Arabic & invoice arithmetic mismatch.
    """
    lines = items or []
    scores = [float(it["score"]) for it in lines if isinstance(it, dict) and isinstance(it.get("score"), (int, float))]
    avg_score = round(sum(scores) / len(scores), 4) if scores else None
    min_score = round(min(scores), 4) if scores else None
    non_ws = len(re.sub(r"\s+", "", text or ""))
    is_core = page_tier != "aux"

    reasons: list[str] = []
    low_critical_samples: list[dict] = []

    if is_core:
        # 1. Core-page confidence gate (tightened to real blurry/misread lines)
        if avg_score is not None and avg_score < PAGE_AVG_SCORE_THRESHOLD:
            reasons.append(f"核心页整体模糊（均分 {avg_score:.2f}）")
        for it in lines:
            if not isinstance(it, dict):
                continue
            ltxt = str(it.get("text") or "")
            lsc = float(it.get("score", 1.0))
            if _CRITICAL_LINE_RE.search(ltxt) and lsc < CRITICAL_LINE_SCORE_THRESHOLD:
                low_critical_samples.append({"text": ltxt[:60], "score": round(lsc, 4)})
        if low_critical_samples:
            worst = min(low_critical_samples, key=lambda x: x["score"])
            reasons.append(f"关键金额/日期行置信度低（{worst['score']:.2f}：{worst['text'][:24]}）")

        if non_ws < 12:
            reasons.append("核心页几乎未识出文字（请核对原图是否清晰）")

        # 2. Red-seal overlap risk (catches PaddleOCR high-score stamp-text merge!)
        if has_red_seal and _STAMP_GARBLE_RE.search(text or ""):
            reasons.append("红章压字疑似串行，建议核对签章/落款行")

    # 3. Mathematical consistency (uppercase vs Arabic yuan, invoice net+tax=total)
    math_issues = check_chinese_uppercase_vs_arabic_amount(text) + check_invoice_arithmetic(text)
    for mi in math_issues:
        reasons.append(mi["message"])

    return {
        "document_id": document_id,
        "filename": filename,
        "page_no": page_no,
        "avg_score": avg_score,
        "min_score": min_score,
        "line_count": len(lines),
        "char_count": non_ws,
        "has_red_seal": has_red_seal,
        "page_tier": page_tier,
        "needs_review": bool(reasons),
        "reasons": reasons,
        "math_issues": math_issues,
    }


# ---------------------------------------------------------------------------
# Sensitive-Data Redactor (before sending extracted text to cloud LLM)
# ---------------------------------------------------------------------------

class SensitivePseudonymizer:
    """In-memory per-audit consistent pseudonymizer for PII/bank digits.

    Replaces identical 18-digit ID numbers, bank accounts, and mobile phones with stable
    anonymous tags (`[已脱敏-身份证#01]`, `[已脱敏-银行账号#01]`, `[已脱敏-手机号#01]`)
    within a single audit run so downstream LLM auditors can verify cross-document identity
    and bank-account consistency without any raw sensitive digits ever leaving the host.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids: dict[str, str] = {}
        self._banks: dict[str, str] = {}
        self._phones: dict[str, str] = {}

    def tag_id_card(self, raw_id: str) -> str:
        key = re.sub(r"\s+", "", raw_id or "").upper()
        with self._lock:
            tag = self._ids.get(key)
            if tag is None:
                tag = f"[已脱敏-身份证#{len(self._ids) + 1:02d}]"
                self._ids[key] = tag
            return tag

    def tag_bank_account(self, digits: str) -> str:
        key = re.sub(r"\D", "", digits or "")
        with self._lock:
            tag = self._banks.get(key)
            if tag is None:
                tag = f"[已脱敏-银行账号#{len(self._banks) + 1:02d}]"
                self._banks[key] = tag
            return tag

    def mask_repeated_accounts(self, text: str) -> tuple[str, int]:
        """Merged Word cells can repeat the same account without repeating its label."""
        with self._lock:
            known = self._banks.copy()
        if not known:
            return text, 0
        count = 0

        def replace(match: re.Match) -> str:
            nonlocal count
            value = match.group()
            if value in known:
                count += 1
                return known[value]
            return value

        return re.sub(r"(?<!\d)\d{12,25}(?!\d)", replace, text), count

    def tag_phone(self, digits: str) -> str:
        key = re.sub(r"\D", "", digits or "")
        with self._lock:
            tag = self._phones.get(key)
            if tag is None:
                tag = f"[已脱敏-手机号#{len(self._phones) + 1:02d}]"
                self._phones[key] = tag
            return tag


def redact_sensitive_text_for_llm(
    text: str,
    *,
    redact_itemized_pricing: bool = True,
    redactor: SensitivePseudonymizer | None = None,
) -> tuple[str, dict[str, int]]:
    """Mask personal ID cards, bank account numbers, mobile phones, and itemized pricing before cloud LLM calls.

    Preserves contract codes, contract grand totals, invoice grand totals, dates, and 20-digit VAT invoice numbers intact.
    When `redactor` is provided, identical sensitive values receive stable per-run pseudonym tags (`#01`, `#02`, ...).
    """
    counts = {"id_cards": 0, "bank_accounts": 0, "phones": 0, "itemized_prices": 0}
    if not text:
        return "", counts

    def _sub_id(m: re.Match) -> str:
        counts["id_cards"] += 1
        return redactor.tag_id_card(m.group(1)) if redactor is not None else "[已脱敏-身份证号]"

    def _sub_bank(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(2))
        if len(digits) < 12 or len(digits) > 25:
            return m.group(0)
        counts["bank_accounts"] += 1
        tag = redactor.tag_bank_account(digits) if redactor is not None else "[已脱敏-银行账号]"
        return f"{m.group(1)}{tag}"

    def _sub_labeled_phone(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(2))
        if len(digits) != 11:
            return m.group(0)
        counts["phones"] += 1
        tag = redactor.tag_phone(digits) if redactor is not None else "[已脱敏-手机号]"
        return f"{m.group(1)}{tag}"

    def _sub_bare_phone(m: re.Match) -> str:
        counts["phones"] += 1
        return redactor.tag_phone(m.group(1)) if redactor is not None else "[已脱敏-手机号]"

    out = text
    if redact_itemized_pricing:
        from .protected_pricing import redact_itemized_pricing_text

        out, _, pricing_cnt, _ = redact_itemized_pricing_text(out)
        counts["itemized_prices"] = pricing_cnt

    out = _ID_CARD_RE.sub(_sub_id, out)
    out = _BANK_ACCOUNT_RE.sub(_sub_bank, out)
    if redactor is not None:
        out, repeated = redactor.mask_repeated_accounts(out)
        counts["bank_accounts"] += repeated
    out = _LABELED_PHONE_RE.sub(_sub_labeled_phone, out)
    out = _BARE_MOBILE_RE.sub(_sub_bare_phone, out)
    return out, counts
